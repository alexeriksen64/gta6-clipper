"""GTA VI auto-clipper: watch top Twitch streams, clip chat explosions, auto-caption them.

    python main.py                       # auto-discover top GTA VI streams (needs Twitch app keys)
    python main.py --channels xqc,kaicenat   # watch specific channels, no keys needed
    python main.py --minutes 340 --set discovery.top_n=5   # timed run with config overrides
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import random
import time
from pathlib import Path

import yaml

from chat import ChatClient
from detector import Spike, SpikeDetector
from publisher import Publisher
from recorder import StreamRecorder

log = logging.getLogger("main")


class Clipper:
    def __init__(self, cfg: dict, fixed_channels: list[str] | None, edit: bool, minutes: float = 0):
        self.cfg = cfg
        self.minutes = minutes
        self.stopping = False
        self.publisher = Publisher()
        self.fixed = [c.lower() for c in fixed_channels] if fixed_channels else None
        self.edit_enabled = edit and cfg["edit"].get("enabled", True)
        self.work = Path(cfg.get("work_dir", "work"))
        self.out = Path(cfg.get("output_dir", "clips"))
        self.out.mkdir(parents=True, exist_ok=True)
        self.detectors: dict[str, SpikeDetector] = {}
        self.recorders: dict[str, StreamRecorder] = {}
        self.info: dict[str, dict] = {}
        self.pending: dict[str, int] = {}
        self.retired: set[str] = set()
        self.queue: asyncio.Queue = asyncio.Queue()
        self.chat = ChatClient(self.on_message)
        self.yt: dict = {}  # key -> YouTubeChat, for campaigns streamed on YouTube
        self.twitch = None
        t = cfg["twitch"]
        t["client_id"] = os.environ.get("TWITCH_CLIENT_ID") or t.get("client_id")
        t["client_secret"] = os.environ.get("TWITCH_CLIENT_SECRET") or t.get("client_secret")
        if self.fixed or cfg.get("campaign_mode"):
            if t.get("client_id") and t.get("client_secret"):
                from discovery import Twitch
                self.twitch = Twitch(t["client_id"], t["client_secret"])
        else:
            from discovery import Twitch
            if not t.get("client_id") or not t.get("client_secret"):
                raise SystemExit("Set twitch.client_id/client_secret in config.yaml, or use --channels.")
            self.twitch = Twitch(t["client_id"], t["client_secret"])

    # -- chat ------------------------------------------------------------------
    def on_message(self, channel, user, text, ts):
        det = self.detectors.get(channel)
        if det:
            det.add(ts, user, text)

    # -- which streams to watch ------------------------------------------------
    def campaign_for(self, channel: str) -> dict | None:
        for c in self.cfg.get("campaigns") or []:
            if channel in [x.lower() for x in c.get("channels", [])]:
                return c
        return None

    async def pick_channels(self) -> list[str]:
        d = self.cfg["discovery"]
        if self.fixed:
            chans = self.fixed
        elif self.cfg.get("campaign_mode"):
            chans = sorted({x.lower() for c in self.cfg.get("campaigns") or [] for x in c["channels"]})
        else:
            chans = None
        if chans is not None:
            yt_keys = [c for c in chans if (self.campaign_for(c) or {}).get("youtube")]
            tw = [c for c in chans if c not in yt_keys]
            if self.twitch and tw:  # refresh live status / current game
                live = await asyncio.to_thread(self.twitch.channel_status, tw)
                for c in tw:
                    self.info[c] = live.get(c, {"login": c, "offline": True})
            for c in yt_keys:
                st = self.yt[c].status if c in self.yt else None
                self.info[c] = ({"login": c, "title": st.get("title", ""), "platform": "youtube"}
                                if st else {"login": c, "offline": True, "platform": "youtube"})
            return chans
        top = await asyncio.to_thread(
            self.twitch.top_streams, self.cfg["game_names"], d["top_n"] + 3,
            d.get("min_viewers", 0), d.get("languages") or [])
        for s in top:
            self.info[s["login"]] = s
        excl = {c.lower() for c in d.get("exclude_channels", [])}
        ranked = [s["login"] for s in top if s["login"] not in excl]
        # hysteresis: keep a stream we already watch while it's within top_n+3
        keep = [c for c in ranked if c in self.detectors]
        new = [c for c in ranked if c not in self.detectors]
        chosen = (keep + new)[: d["top_n"]] if len(keep) >= d["top_n"] else keep + new[: d["top_n"] - len(keep)]
        chosen += [c.lower() for c in d.get("include_channels", []) if c.lower() not in chosen]
        return chosen

    async def discovery_loop(self):
        while True:
            if self.stopping:  # keep the task alive; run() exits via stop_after()
                await asyncio.sleep(5)
                continue
            try:
                wanted = set(await self.pick_channels())
                now = time.time()
                for c in wanted - set(self.detectors):
                    camp = self.campaign_for(c) or {}
                    det_cfg = {**self.cfg["detection"], **(camp.get("detection") or {})}
                    self.detectors[c] = SpikeDetector(c, det_cfg, now)
                    yt_url = camp.get("youtube")
                    if yt_url and c not in self.yt:
                        from youtube import YouTubeChat
                        self.yt[c] = YouTubeChat(c, yt_url, self.on_message, self.set_stream_url)
                        asyncio.create_task(self.yt[c].run())
                    if c not in self.recorders:
                        self.recorders[c] = StreamRecorder(c, self.work, self.cfg["recording"], url=yt_url)
                        self.recorders[c].start()
                    self.retired.discard(c)
                for c in set(self.detectors) - wanted:
                    del self.detectors[c]
                    self.retired.add(c)  # recorder stops once pending clips finish
                await self.chat.set_channels({c for c in self.detectors if c not in self.yt})
                log.info("watching: %s", ", ".join(
                    f"{c}({self.info.get(c, {}).get('viewers', '?')})" for c in sorted(self.detectors)))
            except Exception as e:  # noqa: BLE001
                log.error("discovery failed: %s", e)
            await asyncio.sleep(self.cfg["discovery"].get("refresh_seconds", 300))

    def set_stream_url(self, channel: str, url: str):
        """YouTube: switch the recorder to the video that is actually live."""
        rec = self.recorders.get(channel)
        if rec and rec.url != url:
            log.info("recorder %s -> %s", channel, url)
            rec.url = url
            rec.stop()
            rec.next_start = 0  # restart right away with the new address

    async def viewer_clip_loop(self):
        """Small streamers: chat is often too slow to spike, but viewers make Twitch clips of the
        best moments. When one appears, cut the same moment from our own recording."""
        chans = [c for camp in self.cfg.get("campaigns") or [] if camp.get("viewer_clips")
                 for c in camp.get("channels", [])]
        if not chans or not self.twitch:
            return await asyncio.Event().wait()  # nothing to do; keep the task alive
        ids, seen = {}, set()
        since = time.time()
        while True:
            try:
                if len(ids) < len(chans):
                    ids = await asyncio.to_thread(self.twitch.user_ids, chans)
                iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(since - 120))
                for login, bid in ids.items():
                    if login not in self.detectors or self.stopping:
                        continue
                    for cl in await asyncio.to_thread(self.twitch.new_clips, bid, iso):
                        if cl["id"] in seen:
                            continue
                        seen.add(cl["id"])
                        created = time.mktime(time.strptime(cl["created_at"], "%Y-%m-%dT%H:%M:%SZ")) - time.timezone
                        if created < since:
                            continue  # made before this run started
                        dur = float(cl.get("duration") or 30)
                        log.info("✂️ viewer clip on %s: %s (%.0fs)", login, cl.get("title", ""), dur)
                        # Viewers hit "Clip" right after the funny part, so the punchline is near the
                        # end of their clip: mark it ~6s before creation (used for the opening hook).
                        spike = Spike(channel=login, start_ts=created - 3, trigger_ts=created,
                                      rate=0, baseline=0, ratio=0,
                                      top_tokens=[], sample_messages=[])
                        spike.viewer_clip_title = cl.get("title") or ""
                        self.detectors[login].last_trigger = time.time()  # don't double-clip via chat
                        # cut: the viewer's clip length before the click + a few seconds after
                        asyncio.create_task(self.handle_spike(spike, pre=dur + 1, post=4))
            except Exception as e:  # noqa: BLE001
                log.warning("viewer clip check failed: %s", e)
            await asyncio.sleep(20)

    def in_gta(self, c: str) -> bool:
        game = (self.info.get(c) or {}).get("game")
        if game is None:
            return True  # unknown (no Twitch keys) — assume yes
        return any(g.lower() in game.lower() or game.lower() in g.lower() for g in self.cfg["game_names"])

    async def audio_loop(self):
        """Audio campaigns: every couple of minutes, look at the last minute of each stream for a
        stretch where nobody talks; if it's a dark (night) scene, make a silent clip with text."""
        camps = self.cfg.get("audio_campaigns") or []
        if not camps:
            return await asyncio.Event().wait()
        import audiomode
        from audiomode import TrackRotation
        rot = {cp["name"]: TrackRotation(cp["tracks"]) for cp in camps}
        last = {}
        made = 0
        await asyncio.sleep(120)  # let the buffers fill
        while True:
            for cp in camps:
                if self.stopping or made >= int(cp.get("max_per_run", 25)):
                    continue
                targets = cp.get("apply_to", "all")
                for c, rec in list(self.recorders.items()):
                    if c not in self.detectors or (targets != "all" and c not in targets):
                        continue
                    if not self.in_gta(c) or time.time() - last.get((cp["name"], c), 0) < cp.get("cooldown_seconds", 480):
                        continue
                    try:
                        clip = await asyncio.to_thread(self._audio_candidate, cp, c, rec, audiomode)
                    except Exception as e:  # noqa: BLE001
                        log.warning("audio mode %s failed: %s", c, e)
                        continue
                    if not clip:
                        continue
                    last[(cp["name"], c)] = time.time()
                    made += 1
                    track = rot[cp["name"]].next()
                    meta = {
                        "id": clip["id"], "channel": c, "audio_campaign": cp["name"],
                        "campaign": cp["name"], "campaign_url": cp.get("url") or None,
                        "file": str(clip["file"]), "track": track, "scene": clip["scene"],
                        "on_screen_text": clip["text"], "platforms": cp.get("platforms"),
                        "viewers": (self.info.get(c) or {}).get("viewers"), "hype_ratio": 0,
                        "top_chat_tokens": [],
                        "post_caption": (f"{track} – {cp.get('artist', '')} | {cp.get('project', '')} 🌃\n"
                                         + " ".join(pick_hashtags(cp))).strip(),
                    }
                    (self.out / f"{meta['id']}.json").write_text(json.dumps(meta, indent=2))
                    await asyncio.to_thread(self.publisher.publish, meta)
                    log.info("🎵 %s quiet %s clip from %s → %s", cp["name"], clip["scene"], c, track)
            await asyncio.sleep(90)

    def _audio_candidate(self, cp: dict, c: str, rec, audiomode) -> dict | None:
        end = rec.covered_until()
        if not end:
            return None
        look = float(cp.get("look_back_seconds", 75))
        audio, start = rec.audio(end - look, end)
        if audio is None or len(audio) < 16000 * 10:
            return None
        speech = audiomode.speech_spans(audio)
        if speech is None:
            log.warning("audio mode needs faster-whisper (speech detector) — skipping")
            return None
        win = audiomode.quiet_window(speech, len(audio) / 16000, float(cp.get("min_seconds", 10)),
                                     float(cp.get("max_seconds", 14)))
        if not win:
            return None
        a, b = start + win[0], start + win[1]
        cid = f"{time.strftime('%Y%m%d-%H%M%S', time.localtime(a))}_{c}_audio"
        jobdir = self.work / "jobs" / cid
        jobdir.mkdir(parents=True, exist_ok=True)
        raw = jobdir / "raw.mp4"
        if not rec.cut(a, b, raw):
            return None
        lum = audiomode.brightness(raw)
        night = lum is not None and lum < float(cp.get("night_max_brightness", 70))
        if cp.get("night_only", True) and not night:
            return None
        text = random.choice(cp["on_screen_text"])
        out = self.out / f"{cid}.mp4"
        audiomode.render_silent(raw, out, text, cp.get("credit_format", "").format(channel=c) or None,
                                b - a, self.cfg["edit"].get("caption_font", "Montserrat"))
        return {"id": cid, "file": out, "text": text,
                "scene": "night scene" if night else "daytime scene"}

    # -- housekeeping ----------------------------------------------------------
    async def maintain_loop(self):
        while True:
            for c, rec in list(self.recorders.items()):
                if c in self.retired and not self.pending.get(c):
                    rec.stop()
                    del self.recorders[c]
                    self.retired.discard(c)
                    log.info("stopped %s", c)
                else:
                    await asyncio.to_thread(rec.maintain)
            await asyncio.sleep(5)

    async def tick_loop(self):
        while True:
            now = time.time()
            for det in ([] if self.stopping else list(self.detectors.values())):
                spike = det.tick(now)
                if spike:
                    asyncio.create_task(self.handle_spike(spike))
            await asyncio.sleep(0.5)

    # -- clipping --------------------------------------------------------------
    async def handle_spike(self, s: Spike, pre: float | None = None, post: float | None = None):
        c = s.channel
        rec = self.recorders.get(c)
        if not rec:
            return
        camp = self.campaign_for(c)
        info = self.info.get(c, {})
        if camp and camp.get("require_game") and info.get("game") is not None and "game" in info:
            if not any(g.lower() in info["game"].lower() or info["game"].lower() in g.lower()
                       for g in self.cfg["game_names"]):
                log.info("skip %s spike: streaming '%s', campaign needs GTA VI", c, info["game"])
                return
        words = (camp or {}).get("title_must_contain")
        if words and not info.get("offline"):
            title = (info.get("title") or "").lower()
            if title and not any(w.lower() in title for w in words):
                log.info("skip %s spike: stream title '%s' doesn't mention %s", c, title[:60], words)
                return
        self.pending[c] = self.pending.get(c, 0) + 1
        try:
            cc = self.cfg["clip"]
            off = float(cc.get("latency_offset_seconds", 0))
            start = s.start_ts - (cc["pre_seconds"] if pre is None else pre) + off
            end = s.trigger_ts + (cc["post_seconds"] if post is None else post) + off
            tokens = " ".join(t for t, _ in s.top_tokens[:4])
            if getattr(s, "viewer_clip_title", None) is None:
                log.info("🔥 %s chat x%.1f (%.1f/s vs %.1f/s) — %s", c, s.ratio, s.rate, s.baseline, tokens)
            deadline = time.time() + (cc["post_seconds"] if post is None else post) + 60
            while rec.covered_until() < end and time.time() < deadline:
                await asyncio.sleep(2)
            vtitle = getattr(s, "viewer_clip_title", None)
            tag = "viewerclip" if vtitle is not None else f"x{s.ratio:.1f}"
            clip_id = f"{time.strftime('%Y%m%d-%H%M%S', time.localtime(s.start_ts))}_{c}_{tag}"
            jobdir = self.work / "jobs" / clip_id
            jobdir.mkdir(parents=True, exist_ok=True)
            raw = jobdir / "raw.mp4"
            if not await asyncio.to_thread(rec.cut, start, end, raw):
                return
            meta = {
                "id": clip_id, "channel": c, "url": (camp or {}).get("youtube") or f"https://twitch.tv/{c}",
                "viewers": self.info.get(c, {}).get("viewers"),
                "stream_title": self.info.get(c, {}).get("title"),
                "clip_start": start, "clip_end": end,
                "chat_rate": s.rate, "chat_baseline": s.baseline, "hype_ratio": s.ratio,
                "top_chat_tokens": s.top_tokens, "chat_sample": s.sample_messages,
                "viewer_clip_title": vtitle,
                "campaign": camp.get("name") if camp else None,
                "campaign_url": camp.get("url") if camp else None,
                "hashtags": pick_hashtags(camp),
                "credit": (camp or {}).get("credit"),
                "caption_text": (camp or {}).get("caption_text"),
                "platforms": (camp or {}).get("platforms"),
                # chat reacts ~3s after the moment; position of that moment inside the clip
                "moment_offset": round(min(max(s.start_ts - 3 - start, 1.5), (end - start) - 1.5), 2),
            }
            for st in stacks_for(self.cfg, c):
                meta.setdefault("also_submit", []).append({"name": st["name"], "url": st.get("url") or ""})
                meta["hashtags"] = merge_tags(meta["hashtags"], st.get("hashtags") or [])
                if st.get("logo"):
                    sp = find_logo(st["logo"])
                    if sp:
                        meta["stack_logo"] = str(sp)
                        meta["stack_logo_width"] = st.get("logo_width")
                    else:
                        meta["warning"] = ((meta.get("warning") or "") +
                                           f" {st['name']} logo file {st['logo']} missing — don't submit this clip to {st['name']}.").strip()
            if camp and camp.get("logo"):
                lp = find_logo(camp["logo"])
                if lp:
                    meta["logo"] = str(lp)
                    meta["logo_position"] = camp.get("logo_position", "top-right")
                    meta["logo_width"] = camp.get("logo_width")
                else:
                    meta["warning"] = (f"Logo file {camp['logo']} missing — this clip has NO logo overlay "
                                       "and will be rejected. Don't submit it.")
                    log.error(meta["warning"])
            raw_out = self.out / "raw" / f"{clip_id}.mp4"
            raw_out.parent.mkdir(parents=True, exist_ok=True)
            raw_out.write_bytes(raw.read_bytes())
            meta["raw_file"] = str(raw_out)
            self.pending[c] += 1  # held until the edit finishes
            await self.queue.put((jobdir, meta, end - start))
        except Exception as e:  # noqa: BLE001
            log.exception("clip failed for %s: %s", c, e)
        finally:
            self.pending[c] -= 1

    async def edit_worker(self):
        from editor import render
        while True:
            jobdir, meta, dur = await self.queue.get()
            c = meta["channel"]
            try:
                if self.edit_enabled:
                    final = self.out / f"{meta['id']}.mp4"
                    res = await asyncio.to_thread(
                        render, jobdir / "raw.mp4", final, self.cfg["edit"], c, dur, meta.get("credit"),
                        meta.get("moment_offset"), meta.get("logo"), meta.get("logo_position", "top-right"),
                        meta.get("logo_width"), meta.get("stack_logo"), meta.get("stack_logo_width"))
                    meta["file"] = str(final)
                    meta["hook"] = res["hook"]
                    meta["transcript"] = " ".join(w["word"] for w in res["words"])
                    log.info("✅ %s", final)
                meta["post_caption"] = make_caption(meta)
                (self.out / f"{meta['id']}.json").write_text(json.dumps(meta, indent=2))
                await asyncio.to_thread(self.publisher.publish, meta)
                with open(self.out / "clips.jsonl", "a", encoding="utf-8") as f:
                    f.write(json.dumps({k: meta.get(k) for k in (
                        "id", "channel", "campaign", "viewers", "hype_ratio", "file", "raw_file",
                        "post_caption", "transcript")}) + "\n")
            except Exception as e:  # noqa: BLE001
                log.exception("edit failed for %s: %s", meta["id"], e)
                # never lose the moment: publish the uncaptioned original instead
                try:
                    meta["file"] = None
                    meta["warning"] = ((meta.get("warning") or "") +
                                       " Editing failed — this is the raw clip without captions/overlay.").strip()
                    meta.setdefault("post_caption", make_caption(meta))
                    (self.out / f"{meta['id']}.json").write_text(json.dumps(meta, indent=2))
                    await asyncio.to_thread(self.publisher.publish, meta)
                except Exception:  # noqa: BLE001
                    log.exception("fallback publish failed for %s", meta["id"])
            finally:
                self.pending[c] = self.pending.get(c, 1) - 1
                self.queue.task_done()

    async def stop_after(self):
        """Timed runs (GitHub Actions): stop clipping, let in-flight clips finish, then exit."""
        await asyncio.sleep(self.minutes * 60)
        log.info("time is up — finishing %d pending clip(s)", sum(self.pending.values()))
        self.stopping = True
        deadline = time.time() + 15 * 60
        while (sum(self.pending.values()) > 0 or not self.queue.empty()) and time.time() < deadline:
            await asyncio.sleep(3)

    async def run(self):
        tasks = [self.chat.run(), self.discovery_loop(), self.maintain_loop(), self.tick_loop(),
                 self.viewer_clip_loop(), self.audio_loop()]
        tasks += [self.edit_worker() for _ in range(int(self.cfg["edit"].get("workers", 1)))]
        tasks = [asyncio.ensure_future(t) for t in tasks]
        if self.minutes:
            tasks.append(asyncio.ensure_future(self.stop_after()))
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for t in done:
                if t.exception():
                    raise t.exception()
        finally:
            for t in tasks:
                t.cancel()
            for r in self.recorders.values():
                r.stop()


def find_logo(path: str) -> Path | None:
    """Find a logo even if its name got a different/duplicated ending, e.g.
    logos/kreekcraft.png.PNG or logos/KreekCraft.jpg for logos/kreekcraft.png."""
    p = Path(path)
    if p.exists():
        return p
    stem = p.name.split(".")[0].lower()
    if p.parent.is_dir():
        for f in sorted(p.parent.iterdir()):
            if f.is_file() and f.name.lower().split(".")[0] == stem:
                return f
    return None


def stacks_for(cfg: dict, channel: str) -> list[dict]:
    """Extra campaigns (e.g. logo campaigns) that every clip of this channel also qualifies for."""
    out = []
    for st in cfg.get("stack_campaigns") or []:
        targets = st.get("apply_to", "all")
        if targets == "all" or channel in [t.lower() for t in targets]:
            out.append(st)
    return out


def merge_tags(tags: list[str], extra: list[str]) -> list[str]:
    seen = {t.lower() for t in tags}
    return tags + [t for t in extra if t.lower() not in seen and not seen.add(t.lower())]


def pick_hashtags(camp: dict | None) -> list[str]:
    """Required hashtags + a random few from the campaign's pool, so posts don't all look the same."""
    import random
    camp = camp or {}
    tags = list(camp.get("hashtags", ["#GTA6", "#GTAVI"]))
    pool = [t for t in camp.get("hashtag_pool") or [] if t not in tags]
    k = min(int(camp.get("hashtag_pool_pick", 3)), len(pool))
    return tags + random.sample(pool, k) if k else tags


def make_caption(meta: dict) -> str:
    """Short hook from what was said + the campaign's required hashtags."""
    words = (meta.get("transcript") or "").split()
    hook = " ".join(words[:9]).strip(" ,.") if words else ""
    if len(words) > 9:
        hook += "…"
    line1 = f"{hook} 😭" if hook else "chat went crazy 😭"
    parts = [line1]
    ct = meta.get("caption_text")
    if isinstance(ct, list) and ct:
        import random
        ct = random.choice(ct)  # rotate required lines so posts don't look identical
    if ct:
        parts.append(ct)
    parts.append(" ".join(meta.get("hashtags") or []))
    return "\n".join(p for p in parts if p).strip()


def apply_overrides(cfg: dict, items: list[str]):
    for item in items:
        key, _, val = item.partition("=")
        node = cfg
        *path, last = key.strip().split(".")
        for k in path:
            node = node.setdefault(k, {})
        node[last] = yaml.safe_load(val) if val.strip() else None


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--channels", help="comma-separated channels (skips auto-discovery)")
    ap.add_argument("--no-edit", action="store_true", help="only save raw clips")
    ap.add_argument("--minutes", type=float, default=0, help="stop after this long (0 = forever)")
    ap.add_argument("--set", action="append", default=[], metavar="KEY=VALUE",
                    help="override config, e.g. --set discovery.top_n=5 --set edit.whisper_model=base")
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args()
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)-5s %(name)s: %(message)s", datefmt="%H:%M:%S")
    cfg = yaml.safe_load(Path(a.config).read_text(encoding="utf-8"))
    apply_overrides(cfg, a.set)
    chans = [c.strip() for c in a.channels.split(",") if c.strip()] if a.channels else None
    try:
        asyncio.run(Clipper(cfg, chans or None, not a.no_edit, a.minutes).run())
    except KeyboardInterrupt:
        print("\nstopped")


if __name__ == "__main__":
    main()
