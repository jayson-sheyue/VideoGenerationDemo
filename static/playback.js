/* Selected video only. Retained players and HTTP ranges reuse already loaded bytes. */
class WorkPlayback {
  constructor({ scope, translate, status, error, quality, player }) {
    Object.assign(this, { scope, translate, status, error, quality });
    this.player = player;
    this.entries = new Map();
    this.info = new Map();
    this.token = 0;
    this.active = null;
    this.intent = false;
    this.bind(player);
  }
  message(key, busy = false) {
    this.status.textContent = key ? this.translate(key) : "";
    this.status.hidden = !key;
    this.status.classList.toggle("buffering", busy);
  }
  bind(v) {
    const current = () => this.active && this.active.video === v;
    v.addEventListener("loadeddata", () => {
      if (!current()) return;
      v.dataset.firstFrameMs = String(
        Math.round(performance.now() - this.active.started),
      );
      this.message(
        this.active.kind === "smooth" ? "smoothReady" : "originalReady",
      );
      this.error.hidden = true;
      clearTimeout(this.stall);
    });
    v.addEventListener("waiting", () => {
      if (current()) this.message("videoBuffering", true);
    });
    v.addEventListener("playing", () => {
      if (current()) this.message("");
    });
    v.addEventListener("play", () => {
      if (!current()) {
        v.pause();
        return;
      }
      if (v.paused) return;
      this.intent = true;
      document.querySelectorAll("video").forEach((other) => {
        if (other !== v) other.pause();
      });
    });
    v.addEventListener("pause", () => {
      if (current() && v.paused) this.intent = false;
    });
    v.addEventListener("error", () => {
      if (current() && v.getAttribute("src")) this.fallback();
    });
  }
  base(job) {
    return `/api/jobs/${job.id}/video?w=${encodeURIComponent(this.scope())}`;
  }
  select(job, autoplay = false) {
    if (this.active?.id === job.id) {
      if (autoplay) this.play();
      return;
    }
    this.pause(true);
    const token = ++this.token;
    clearTimeout(this.poll);
    clearTimeout(this.stall);
    let entry = this.entries.get(job.id);
    if (!entry) {
      const video = document.createElement("video");
      video.controls = true;
      video.playsInline = true;
      video.preload = "auto";
      this.bind(video);
      entry = {
        id: job.id,
        video,
        kind:
          this.quality.value === "smooth" && job.playback_ready
            ? "smooth"
            : "original",
      };
      this.entries.set(job.id, entry);
    }
    this.entries.delete(job.id);
    this.entries.set(job.id, entry);
    const old = this.player;
    old.removeAttribute("id");
    entry.video.id = "player";
    entry.video.hidden = false;
    old.replaceWith(entry.video);
    this.player = entry.video;
    this.active = entry;
    entry.started = performance.now();
    this.intent = autoplay;
    this.error.hidden = true;
    const wanted =
      this.quality.value === "original"
        ? "original"
        : entry.info?.ready || job.playback_ready
          ? "smooth"
          : "original";
    if (!entry.video.getAttribute("src") || entry.kind !== wanted)
      this.source(wanted);
    else
      this.message(
        entry.video.readyState >= 2
          ? entry.kind === "smooth"
            ? "smoothReady"
            : "originalReady"
          : "videoLoading",
        entry.video.readyState < 2,
      );
    if (autoplay) this.play();
    this.trim();
    this.check(job, token);
  }
  source(kind, src = null) {
    const entry = this.active;
    if (!entry) return;
    const play = this.intent,
      position = entry.video.currentTime || 0;
    const url = src || this.base(entry) + "&quality=" + kind;
    if (entry.video.getAttribute("src") === url) return;
    entry.kind = kind;
    entry.video.pause();
    this.intent = play;
    entry.started = performance.now();
    entry.video.src = url;
    entry.video.preload = "auto";
    entry.video.load();
    if (position)
      entry.video.addEventListener(
        "loadedmetadata",
        () => {
          if (this.active === entry && Number.isFinite(entry.video.duration))
            entry.video.currentTime = Math.min(position, entry.video.duration);
        },
        { once: true },
      );
    this.message("videoLoading", true);
    this.error.hidden = true;
    clearTimeout(this.stall);
    const token = this.token;
    this.stall = setTimeout(() => {
      if (token === this.token && this.player.readyState < 2) {
        if (!this.active.alternate) this.fallback();
        else {
          this.message("videoSlow");
          this.error.hidden = false;
        }
      }
    }, 12000);
    if (play) this.play();
  }
  async check(job, token, attempt = 0) {
    try {
      let cached = this.info.get(job.id);
      if (!cached || cached.until < Date.now()) {
        const controller = new AbortController();
        const timeout = setTimeout(() => controller.abort(), 10000);
        const promise = fetch(`/api/jobs/${job.id}/playback`, {
          signal: controller.signal,
          cache: "no-store",
        })
          .then((r) => {
            if (!r.ok) throw new Error("Playback info unavailable");
            return r.json();
          })
          .finally(() => clearTimeout(timeout));
        cached = { promise, until: Date.now() + 1200 };
        this.info.set(job.id, cached);
      }
      const info = await cached.promise;
      if (info.ready) cached.until = Date.now() + 5 * 60000;
      if (token !== this.token || this.active?.id !== job.id) return;
      this.active.info = info;
      if (info.poster_url) this.player.poster = info.poster_url;
      if (
        info.ready &&
        this.quality.value === "smooth" &&
        this.active.kind !== "smooth"
      ) {
        // A user who has begun playing keeps their current stream and position.
        if ((!this.intent && this.player.paused) || this.player.readyState < 2)
          this.source("smooth", info.smooth_url);
        else this.message("smoothNext");
      } else if (
        !info.ready &&
        this.quality.value === "smooth" &&
        this.active.kind !== "smooth" &&
        this.player.readyState >= 2
      )
        this.message(
          info.state === "unavailable"
            ? "previewUnavailable"
            : "previewPreparing",
        );
      if (
        !info.ready &&
        ["preparing", "queued"].includes(info.state) &&
        attempt < 90
      )
        this.poll = setTimeout(() => this.check(job, token, attempt + 1), 2000);
    } catch {
      // Original playback already started. Metadata failure must not hide it.
      if (token === this.token) {
        if (this.player.readyState < 2) this.message("videoSlow");
        if (attempt < 3)
          this.poll = setTimeout(
            () => this.check(job, token, attempt + 1),
            2000,
          );
      }
    }
  }
  play() {
    const entry = this.active,
      token = this.token;
    if (!entry) return;
    this.intent = true;
    entry.video
      .play()
      .then(() => {
        if (this.active !== entry || !this.intent) entry.video.pause();
      })
      .catch((e) => {
        if (this.token === token && e.name === "NotAllowedError") {
          this.intent = false;
          this.message("tapToPlay");
        }
      });
  }
  pause(cancelLoading = false) {
    this.intent = false;
    if (this.active) {
      const v = this.active.video;
      v.pause();
      // Cancel a slow old transfer before a new selection competes for bandwidth.
      if (cancelLoading && v.readyState < 2) {
        v.removeAttribute("src");
        v.load();
      }
    }
  }
  clear() {
    this.pause(true);
    this.token++;
    clearTimeout(this.poll);
    clearTimeout(this.stall);
    this.active = null;
    this.player.hidden = true;
    this.error.hidden = true;
    this.message("");
  }
  trim() {
    while (this.entries.size > 3) {
      const [key, entry] = this.entries.entries().next().value;
      entry.video.pause();
      entry.video.removeAttribute("src");
      entry.video.load();
      this.entries.delete(key);
      this.info.delete(key);
    }
  }
  changeQuality() {
    if (!this.active) return;
    this.active.alternate = false;
    if (this.quality.value === "original") this.source("original");
    else if (this.active.info?.ready)
      this.source("smooth", this.active.info.smooth_url);
    else {
      this.message("previewPreparing");
      this.check(this.active, this.token);
    }
  }
  fallback() {
    if (!this.active) return;
    if (!this.active.alternate) {
      this.active.alternate = true;
      const kind = this.active.kind === "smooth" ? "smooth" : "original";
      this.source(
        kind,
        `/api/jobs/${this.active.id}/stream?quality=${kind}&w=${encodeURIComponent(this.scope())}`,
      );
      this.message("videoAlternate", true);
    } else {
      clearTimeout(this.stall);
      this.error.hidden = false;
      this.message("videoSlow");
    }
  }
  retry() {
    if (!this.active) return;
    this.active.alternate = false;
    this.check(this.active, this.token);
    const kind =
      this.quality.value === "smooth" && this.active.info?.ready
        ? "smooth"
        : "original";
    this.source(
      kind,
      this.base(this.active) + "&quality=" + kind + "&retry=" + Date.now(),
    );
  }
  reset() {
    this.clear();
    for (const entry of this.entries.values()) {
      entry.video.removeAttribute("src");
      entry.video.load();
    }
    this.entries.clear();
    this.info.clear();
  }
}
