import { useCallback, useEffect, useRef, useState } from 'react'
import { Link, useLocation } from 'react-router-dom'
import './index.css'

const SITES = {
  audio: ["YouTube", "YouTube Music", "Spotify (Coming Soon)"],
  video: ["YouTube", "JDownloader"],
  anime: ["AniList"],
  images: ["DuckDuckGo", "GoogleImages", "Alphacoders", "4kwallpapers", "Pinterest"],
  instagram: ["Instagram"],
  default: ["Default"],
}

// Route category → scraper registry category. The /instagram route maps to
// the images registry (Instagram is an image site in core/scrapers.py).
const REGISTRY_CATEGORY = {
  audio: "audio",
  video: "video",
  anime: "anime",
  images: "images",
  instagram: "images",
}

export default function SearchPage() {
  const [query, setQuery] = useState("")
  const [site, setSite] = useState(0)
  const [selected, setSelected] = useState(0)
  const [results, setResults] = useState([])
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState("")
  const [downloading, setDownloading] = useState(false)
  const [downloadProgress, setDownloadProgress] = useState(null)
  const [downloadTitle, setDownloadTitle] = useState("")
  const [queue, setQueue] = useState([])
  const [queueRunning, setQueueRunning] = useState(false)
  const [queueProgress, setQueueProgress] = useState(null)
  const [queueDeliveryMessage, setQueueDeliveryMessage] = useState("")
  const [previewIndex, setPreviewIndex] = useState(null)
  const [audioPlayerIndex, setAudioPlayerIndex] = useState(null)
  const [settingsResponse, setSettingsResponse] = useState(null)
  const streamRef = useRef(null)
  const searchControllerRef = useRef(null)
  const resultRefs = useRef([])
  const thumbButtonRef = useRef(null)
  const lightboxRef = useRef(null)
  const queueRef = useRef([])
  const queueRunnerRef = useRef(false)
  const location = useLocation()

  const category = location.pathname.replace("/", "").replace(/\b\w/g, c => c.toUpperCase()) || "Search"
  const key = location.pathname.replace("/", "").toLowerCase()
  const sites = SITES[key] || SITES.default

  const settingsCategory = REGISTRY_CATEGORY[key] || key
  const settingsSite = sites[site]
  const settingsTarget = `${settingsCategory}:${settingsSite}`
  const settingsState = settingsResponse?.target === settingsTarget ? settingsResponse.settings : null
  const settingsLoading = settingsResponse?.target !== settingsTarget

  useEffect(() => {
    let active = true
    const params = new URLSearchParams({ category: settingsCategory, site: settingsSite })
    fetch(`/api/settings?${params}`)
      .then((r) => r.json())
      .then((d) => { if (active) setSettingsResponse({ target: settingsTarget, settings: d.settings || null }) })
      .catch(() => { if (active) setSettingsResponse({ target: settingsTarget, settings: null }) })
    return () => { active = false }
  }, [settingsTarget, settingsCategory, settingsSite])

  const updateSettings = (next) => {
    setSettingsResponse({ target: settingsTarget, settings: next })
    fetch("/api/settings", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ category: settingsCategory, site: settingsSite, settings: next }),
    }).catch(() => {})
  }

  // Close any open result stream when the page unmounts.
  useEffect(() => () => streamRef.current?.close(), [])

  const handleSubmit = async (e) => {
    e.preventDefault()
    if (!query.trim()) return
    searchControllerRef.current?.abort()
    const controller = new AbortController()
    searchControllerRef.current = controller
    setLoading(true)
    setError("")
    setResults([])
    setSelected(0)
    setPreviewIndex(null)
    const params = new URLSearchParams({
      category: REGISTRY_CATEGORY[key] || key,
      site: sites[site],
      q: query,
    })
    // Instagram streams results live as the scraper finds them (same as the
    // TUI); every other site keeps the one-shot endpoint.
    if (key === "instagram") {
      streamRef.current?.close()
      const src = new EventSource(`/api/search/stream?${params}`)
      streamRef.current = src
      let settled = false
      src.onmessage = (e) => {
        const data = JSON.parse(e.data)
        if (data.result) {
          setResults((prev) => {
            const id = data.result.id || data.result.title
            const i = prev.findIndex((r) => (r.id || r.title) === id)
            if (i >= 0) {
              const next = [...prev]
              next[i] = data.result
              return next
            }
            return [...prev, data.result]
          })
        } else if (data.error) {
          settled = true
          setError(data.error)
          setLoading(false)
          src.close()
        } else if (data.done) {
          settled = true
          setLoading(false)
          src.close()
        }
      }
      src.onerror = () => {
        src.close()
        if (!settled) {
          setError("Connection lost — is the server running?")
          setLoading(false)
        }
      }
      return
    }
    try {
      const res = await fetch(`/api/search?${params}`, { signal: controller.signal })
      if (!res.ok) {
        setError(`Server error (${res.status})`)
        return
      }
      const data = await res.json()
      setResults(data.results || [])
      if (data.error && !data.results?.length) setError(data.error)
    } catch {
      if (err.name !== "AbortError") setError("Network error — is the server running?")
    } finally {
      if (searchControllerRef.current === controller) setLoading(false)
    }
  }

  const clearSearch = () => {
    streamRef.current?.close()
    streamRef.current = null
    searchControllerRef.current?.abort()
    searchControllerRef.current = null
    setQuery("")
    setResults([])
    setError("")
    setLoading(false)
    setSelected(0)
    setPreviewIndex(null)
    setAudioPlayerIndex(null)
    setDownloadProgress(null)
    setDownloadTitle("")
  }

  function listenToStream(jobId, context = {}) {
    const src = new EventSource(`/api/download/${jobId}/stream`)
    let settled = false
    src.onmessage = (e) => {
      const data = JSON.parse(e.data)
      setDownloadProgress(data)
      if (data.status === "done" || data.status === "error") {
        settled = true
        setDownloading(false)
        src.close()
        if (data.status === "done" && data.filename) {
          (async () => {
            try {
              const r = await fetch(`/api/download/${jobId}/file`)
              if (!r.ok) {
                throw new Error("File not ready")
              }
              const blob = await r.blob()
              if (context.collectFile) {
                context.onSettled?.({ ...data, status: "ready", blob })
                return
              }
              triggerBlobDownload(blob, data.filename || 'download.mp3')
              context.onSettled?.(data)
            } catch (err) {
              console.error("Auto-download failed:", err)
              context.onSettled?.({ status: "error", error: "Could not retrieve the completed file" })
            }
          })()
        } else if (context.fromQueue) {
          context.onSettled?.(data)
        }
      }
    }
    src.onerror = () => {
      src.close()
      if (!settled) {
        setDownloadProgress({ status: "error", error: "Connection lost" })
        setDownloading(false)
        if (context.fromQueue) context.onSettled?.({ status: "error", error: "Connection lost" })
      }
    }
  }

  const startDownload = useCallback(async (id, title, item, context = {}) => {
    if (downloading && !context.fromQueue) return
    setDownloading(true)
    setDownloadProgress(null)
    setDownloadTitle(title)
    try {
      const res = await fetch("/api/download", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        // Send the full result (id + thumbnail + title), not just the id:
        // the download functions need the thumbnail URL to fetch and embed
        // the square cover into the finished file.
        body: JSON.stringify({
          category: context.category || REGISTRY_CATEGORY[key] || key,
          site: context.site || sites[site],
          id,
          item: item || { id },
          settings: context.settings ?? settingsState ?? undefined,
        }),
      })
      const job = await res.json()
      if (job.status === "error") {
        setDownloadProgress({ status: "error", error: job.error })
        setDownloading(false)
        if (context.fromQueue) context.onSettled?.({ status: "error", error: job.error })
      } else {
        listenToStream(job.job_id, context)
      }
    } catch {
      setDownloadProgress({ status: "error", error: "Network error — is the server running?" })
      setDownloading(false)
      if (context.fromQueue) context.onSettled?.({ status: "error", error: "Network error — is the server running?" })
    }
  }, [downloading, key, settingsState, sites, site])



  const toggleQueueItem = (result) => {
    setQueueDeliveryMessage("")
    const itemKey = `${REGISTRY_CATEGORY[key] || key}|${sites[site]}|${result.id || result.title}`
    setQueue((current) => current.some((entry) => entry.key === itemKey)
      ? current.filter((entry) => entry.key !== itemKey)
      : [...current, {
          key: itemKey, id: result.id, title: result.title, item: result,
          category: REGISTRY_CATEGORY[key] || key, site: sites[site],
          settings: settingsState,
          state: "queued",
        }])
  }

  useEffect(() => { queueRef.current = queue }, [queue])

  const downloadQueue = async () => {
    if (queueRunnerRef.current || !queue.length) return
    queueRunnerRef.current = true
    setQueueRunning(true)
    setQueueDeliveryMessage("")
    let entries = [...queueRef.current]
    let failed = false
    for (let index = 0; index < entries.length; index += 1) {
      const entry = entries[index]
      if (entry.state === "downloaded") continue
      entries = entries.map((item, i) => i === index ? { ...item, state: "downloading" } : item)
      queueRef.current = entries
      setQueue(entries)
      setQueueProgress({ index: index + 1, total: entries.length, title: entry.title, waiting: false })
      const result = await new Promise((resolve) => {
        startDownload(entry.id, entry.title, entry.item, {
          fromQueue: true, category: entry.category, site: entry.site, settings: entry.settings,
          collectFile: true,
          onSettled: resolve,
        })
      })
      if (result.status !== "ready" || !result.blob) {
        entries = entries.map((item, i) => i === index ? { ...item, state: "error", error: result.error || "Could not retrieve the completed file" } : item)
        queueRef.current = entries
        setQueue(entries)
        setQueueDeliveryMessage(`Could not send “${entry.title}”. Retry the queue after checking the error on this item.`)
        failed = true
        break
      }

      triggerBlobDownload(result.blob, result.filename || "download.mp3")
      entries = entries.map((item, i) => i === index ? { ...item, state: "downloaded", error: "" } : item)
      queueRef.current = entries
      setQueue(entries)
    }
    queueRunnerRef.current = false
    setQueueRunning(false)
    setQueueProgress(null)
    if (!failed) setQueueDeliveryMessage("All selected songs were sent individually to your browser.")
  }

  const selectedItem = results.length ? results[selected] : null
  const previewItem = previewIndex === null ? null : results[previewIndex]
  const audioPlayerItem = audioPlayerIndex === null ? null : results[audioPlayerIndex]
  const isPreviewOpen = previewIndex !== null
  const canPreviewAudio = key === "audio" && (sites[site] === "YouTube" || sites[site] === "YouTube Music")

  const playAudioPreview = (index) => {
    const item = results[index]
    if (!item?.id) return
    setAudioPlayerIndex(index)
    setSelected(index)
  }

  const isSameOrigin = (u) => u && u.startsWith("/")
  const thumbnailUrl = (item) => isSameOrigin(item.thumbnail)
    ? item.thumbnail
    : `/api/thumbnail?url=${encodeURIComponent(item.thumbnail)}`

  const showPreview = useCallback((index) => {
    if (index < 0 || index >= results.length) return
    setPreviewIndex(index)
    setSelected(index)
  }, [results.length])

  const closePreview = () => {
    setPreviewIndex(null)
    thumbButtonRef.current?.focus()
  }

  useEffect(() => {
    resultRefs.current[selected]?.scrollIntoView({ block: "nearest" })
  }, [selected, results.length])

  useEffect(() => {
    if (!isPreviewOpen) return
    lightboxRef.current?.focus()
    const previousOverflow = document.body.style.overflow
    document.body.style.overflow = "hidden"
    return () => { document.body.style.overflow = previousOverflow }
  }, [isPreviewOpen])

  useEffect(() => {
    if (!results.length) return
    const onKey = (e) => {
      if (previewIndex !== null) {
        if (e.key === "Escape") {
          e.preventDefault()
          closePreview()
        } else if (e.key === "ArrowRight") {
          e.preventDefault()
          showPreview(Math.min(previewIndex + 1, results.length - 1))
        } else if (e.key === "ArrowLeft") {
          e.preventDefault()
          showPreview(Math.max(previewIndex - 1, 0))
        } else if (e.key === "Enter") {
          e.preventDefault()
          if (!e.repeat && previewItem) {
            startDownload(previewItem.id, previewItem.title, previewItem)
          }
        } else if (e.key === "ArrowUp" || e.key === "ArrowDown") {
          e.preventDefault()
        }
        return
      }

      if (e.key === "ArrowUp" || e.key === "ArrowDown") {
        e.preventDefault()
        const offset = e.key === "ArrowUp" ? -1 : 1
        const nextIndex = (selected + offset + results.length) % results.length
        setSelected(nextIndex)
        resultRefs.current[nextIndex]?.focus({ preventScroll: true })
      } else if (e.key === "Enter") {
        const target = e.target
        const isInteractive = target instanceof Element && target.closest(
          'input, textarea, select, button, a, [contenteditable="true"]',
        )
        if (isInteractive || e.repeat) return
        e.preventDefault()
        const item = results[selected]
        if (item) startDownload(item.id, item.title, item)
      }
    }
    window.addEventListener("keydown", onKey)
    return () => window.removeEventListener("keydown", onKey)
  }, [results, selected, previewIndex, previewItem, downloading, settingsState, key, site, sites, showPreview, startDownload])

  return (
    <div className="board board_full">
      <Link to="/" className="back_link top_left">← Back</Link>

      <div className="search_board">
        <div className="page_title">{category}</div>

        <form className="search_bar_line" onSubmit={handleSubmit}>
          <select
            className="site_select"
            value={site}
            onChange={(e) => setSite(Number(e.target.value))}
          >
            {sites.map((s, i) => (
              <option key={s} value={i}>{s}</option>
            ))}
          </select>

          <div className="search_input_wrap">
            <input
              className="search_input"
              type="text"
              placeholder={key === "instagram" ? "@username or Instagram URL" : "Enter your search…"}
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              autoFocus
            />
            {query && (
              <button type="button" className="clear_button" onClick={clearSearch} aria-label="Clear search, results, thumbnail, and status" title="Clear search and results">×</button>
            )}
          </div>
          <button className="search_button" type="submit">Search</button>
        </form>

        <div className="box_grid">
          <div className="box results_box">
            <div className="box_header">RESULTS</div>
            <div className="box_body">
              {results.length === 0 ? (
                <div className="results_empty">
                  {loading ? "Fetching…" : error ? error : "No results yet. Search above."}
                </div>
              ) : (
                <>
                  {results.map((r, i) => {
                    const queued = queue.some((entry) =>
                      entry.category === (REGISTRY_CATEGORY[key] || key) &&
                      entry.site === sites[site] && entry.id === r.id
                    )
                    return (
                      <div
                        key={r.id || i}
                        ref={(element) => { resultRefs.current[i] = element }}
                        className={`result_item${i === selected ? " active" : ""}`}
                        tabIndex={i === selected ? 0 : -1}
                        aria-label={`${r.title}. Press Enter to download.`}
                        onClick={() => setSelected(i)}
                        onFocus={() => setSelected(i)}
                        onMouseEnter={() => setSelected(i)}
                      >
                        <input
                          className="result_checkbox"
                          type="checkbox"
                          checked={queued}
                          aria-label={`${queued ? "Remove" : "Add"} ${r.title} ${queued ? "from" : "to"} download queue`}
                          onClick={(e) => e.stopPropagation()}
                          onChange={() => toggleQueueItem(r)}
                        />
                        <span className="result_title">{r.title}</span>
                        {canPreviewAudio && (
                          <button
                            className={`preview_play_btn${audioPlayerIndex === i ? " is_playing" : ""}`}
                            type="button"
                            aria-label={`${audioPlayerIndex === i ? "Pause" : "Play preview of"} ${r.title}`}
                            title={audioPlayerIndex === i ? "Pause preview" : "Play preview"}
                            onClick={(e) => {
                              e.stopPropagation()
                              if (audioPlayerIndex === i) setAudioPlayerIndex(null)
                              else playAudioPreview(i)
                            }}
                          >{audioPlayerIndex === i ? "Ⅱ" : "▶"}</button>
                        )}
                        <button
                          className="download_btn"
                          onClick={(e) => {
                            e.stopPropagation()
                            startDownload(r.id, r.title, r)
                          }}
                        >
                          Download
                        </button>
                      </div>
                    )
                  })}
                  {loading && <div className="results_empty">Fetching more…</div>}
                </>
              )}
            </div>
          </div>

          <div className="box thumb_box">
            <div className="box_header">THUMBNAIL</div>
            <div className="box_body thumb_body">
              {selectedItem && selectedItem.thumbnail ? (
                <button
                  ref={thumbButtonRef}
                  className="thumb_button"
                  type="button"
                  onClick={() => showPreview(selected)}
                  aria-label={`Enlarge thumbnail for ${selectedItem.title}`}
                  title="Click to enlarge"
                >
                  <img
                    className="thumb_img"
                    src={thumbnailUrl(selectedItem)}
                    alt={selectedItem.title}
                  />
                </button>
              ) : (
                <div className="thumb_message">
                  {loading ? "Loading…" : (results.length === 0 ? "No thumbnail" : "No thumbnail")}
                </div>
              )}
            </div>
          </div>

          <div className="box settings_box">
            <div className="box_header">SETTINGS</div>
            <div className="box_body">
              {settingsLoading ? (
                <div className="box_message">Loading settings…</div>
              ) : settingsState ? (
                <TuiSettings category={key} settings={settingsState} onChange={updateSettings} />
              ) : (
                <div className="box_message">No settings for this source.</div>
              )}
            </div>
          </div>

          <div className="box status_box">
            <div className="box_header">STATUS</div>
            <div className="box_body status_body">
              {canPreviewAudio && audioPlayerItem && (
                <div className="audio_preview">
                  <div className="audio_preview_now" title={audioPlayerItem.title}>
                    <span className="audio_preview_label">NOW PLAYING</span>
                    <span className="audio_preview_title">{audioPlayerItem.title}</span>
                  </div>
                  <iframe
                    key={audioPlayerItem.id}
                    className="audio_preview_frame"
                    src={`https://www.youtube-nocookie.com/embed/${encodeURIComponent(audioPlayerItem.id)}?autoplay=1&controls=1&rel=0&playsinline=1`}
                    title={`Audio preview: ${audioPlayerItem.title}`}
                    allow="autoplay; encrypted-media; picture-in-picture"
                    referrerPolicy="strict-origin-when-cross-origin"
                  />
                  <button className="audio_next_btn" type="button" disabled={audioPlayerIndex >= results.length - 1} onClick={() => playAudioPreview(audioPlayerIndex + 1)}>
                    Next result →
                  </button>
                </div>
              )}
              <div className="download_status_section">
                {downloadProgress && <div className="download_status_heading">DOWNLOAD STATUS</div>}
              {downloadProgress ? (
                <StatusView progress={downloadProgress} title={downloadTitle} />
              ) : (
                <div className="box_message">{audioPlayerItem ? "Nothing downloading yet." : "No download yet."}</div>
              )}
              </div>
            </div>
          </div>
        </div>

        <section className={`download_queue${queue.length ? " is_open" : ""}`} aria-hidden={!queue.length}>
          <div className="queue_header">
            <div>
              <div className="queue_title">DOWNLOAD QUEUE <span>{queue.length}</span></div>
              <div className="queue_hint">Selected songs stay here while you search.</div>
            </div>
            <div className="queue_actions">
              <button type="button" className="queue_clear" disabled={queueRunning} onClick={() => { setQueue([]); setQueueDeliveryMessage("") }}>Clear all</button>
              <button type="button" className="search_button queue_download" disabled={queueRunning || !queue.some((item) => item.state !== "downloaded")} onClick={downloadQueue}>
                {queueRunning ? "Sending songs…" : queue.some((item) => item.state === "error") ? "Retry remaining" : "Download selected"}
              </button>
            </div>
          </div>
          {queueProgress && <div className="queue_progress">Downloading {queueProgress.index} of {queueProgress.total}: {queueProgress.title}</div>}
          {queueDeliveryMessage && <div className="queue_delivery_message">{queueDeliveryMessage}</div>}
          <div className="queue_list">
            {queue.map((entry) => (
              <div className="queue_item" key={entry.key}>
                <span className={`queue_state queue_state_${entry.state}`} aria-label={entry.state} title={entry.error || entry.state}>{entry.state === "downloaded" ? "✓" : entry.state === "error" ? "!" : entry.state === "downloading" ? "↓" : "♪"}</span>
                <span className="queue_item_title" title={entry.title}>{entry.title}</span>
                <span className="queue_source">{entry.site}</span>
                <button type="button" className="queue_remove" disabled={queueRunning} aria-label={`Remove ${entry.title} from queue`} onClick={() => setQueue((current) => current.filter((item) => item.key !== entry.key))}>×</button>
              </div>
            ))}
          </div>
        </section>
      </div>

      {previewItem && (
        <div className="thumb_lightbox" onClick={closePreview}>
          <div
            ref={lightboxRef}
            className="lightbox_dialog"
            role="dialog"
            aria-modal="true"
            aria-labelledby="lightbox_title"
            tabIndex={-1}
            onClick={(e) => e.stopPropagation()}
          >
            <button
              className="lightbox_close"
              type="button"
              onClick={closePreview}
              aria-label="Close enlarged thumbnail"
              title="Close (Esc)"
            >
              ×
            </button>

            <div className="lightbox_media">
              {previewItem.thumbnail ? (
                <img
                  key={previewItem.id || previewIndex}
                  className="lightbox_img"
                  src={thumbnailUrl(previewItem)}
                  alt={previewItem.title}
                />
              ) : (
                <div className="lightbox_empty">No thumbnail available</div>
              )}
            </div>

            <div className="lightbox_caption">
              <span className="lightbox_title" id="lightbox_title">{previewItem.title}</span>
              <span className="lightbox_hint">Enter to download · Esc to close</span>
            </div>

            {previewIndex < results.length - 1 && (
              <button
                className="lightbox_nav lightbox_next"
                type="button"
                onClick={() => showPreview(previewIndex + 1)}
                aria-label="Next post"
                title="Next post (Right arrow)"
              >
                &gt;
              </button>
            )}
            {previewIndex > 0 && (
              <button
                className="lightbox_nav lightbox_previous"
                type="button"
                onClick={() => showPreview(previewIndex - 1)}
                aria-label="Previous post"
                title="Previous post (Left arrow)"
              >
                &lt;
              </button>
            )}
          </div>
        </div>
      )}
    </div>
  )
}

function StatusView({ progress, title }) {
  if (progress.status === "done") {
    return (
      <div className="status_content">
        <div className="status_done">✓ Complete</div>
        <div className="status_sub">{title}</div>
      </div>
    )
  }

  if (progress.status === "error") {
    return (
      <div className="status_content">
        <div className="status_error">✗ {progress.error}</div>
      </div>
    )
  }

  if (progress.warning && progress.status === "done") {
    return (
      <div className="status_content">
        <div className="status_done">✓ Complete</div>
        <div className="status_sub">{title}</div>
        <div className="status_warning">⚠ {progress.warning}</div>
      </div>
    )
  }

  if (progress.status === "started") {
    return (
      <div className="status_content">
        <div className="status_sub">{progress.message || "Starting…"}</div>
        <div className="status_sub">{title}</div>
      </div>
    )
  }

  const pct = progress.percent_num || 0
  const pctStr = progress.human || `${Math.round(pct)}%`
  const speedStr = progress.speed || ""
  const etaStr = progress.eta || ""
  const remaining = progress.total_bytes
    ? formatBytes(progress.total_bytes - progress.downloaded_bytes)
    : ""

  return (
    <div className="status_content">
      <div className="status_sub">{title}</div>
      <div className="progress_bar_wrap">
        <div className="progress_fill" style={{ width: pct + "%" }} />
      </div>
      <div className="status_row">
        <span className="status_label">Progress:</span>
        <span className="status_value">{pctStr}</span>
      </div>
      {progress.message && (
        <div className="status_row">
          <span className="status_value status_log">{progress.message.slice(-80)}</span>
        </div>
      )}
      {progress.warning && (
        <div className="status_row">
          <span className="status_warning">⚠ {progress.warning}</span>
        </div>
      )}
      {speedStr && (
        <div className="status_row">
          <span className="status_label">Speed:</span>
          <span className="status_value">{speedStr}</span>
        </div>
      )}
      {etaStr && (
        <div className="status_row">
          <span className="status_label">ETA:</span>
          <span className="status_value">{etaStr}</span>
        </div>
      )}
      {remaining && (
        <div className="status_row">
          <span className="status_label">Remaining:</span>
          <span className="status_value">{remaining}</span>
        </div>
      )}
    </div>
  )
}

function formatBytes(n) {
  if (!n || n <= 0) return ""
  const units = ["B", "KB", "MB", "GB"]
  let i = 0
  let v = n
  while (v >= 1024 && i < units.length - 1) {
    v /= 1024
    i++
  }
  return `${v.toFixed(v >= 10 ? 0 : 1)} ${units[i]}`
}

function triggerBlobDownload(blob, filename) {
  const url = URL.createObjectURL(blob)
  const link = document.createElement("a")
  link.href = url
  link.download = filename
  document.body.appendChild(link)
  link.click()
  link.remove()
  window.setTimeout(() => URL.revokeObjectURL(url), 60_000)
}

function TuiSettings({ category, settings, onChange }) {
  if (category === "anime") return <AnimeSettingsPanel settings={settings} onChange={onChange} />

  const values = settings.values || {}
  const textValues = settings.text_values || {}
  const visible = (field) => !field.when || !!values[field.when]
  const updateValue = (option, checked) => {
    const nextValues = { ...values, [option]: checked }
    if (checked) {
      for (const group of settings.exclusive_groups || []) {
        if (group.includes(option)) for (const member of group) if (member !== option) nextValues[member] = false
      }
    } else {
      const group = (settings.required_groups || []).find((items) => items.includes(option))
      if (group && !group.some((member) => member !== option && nextValues[member])) return
    }
    onChange({ ...settings, values: nextValues })
  }
  const updateText = (field, value) => onChange({ ...settings, text_values: { ...textValues, [field]: value } })
  const groups = settings.groups || [{ title: settings.label || "Options", options: settings.options || [] }]

  return (
    <div className="anime_settings tui_settings">
      {groups.map((group) => (
        <section className="tui_setting_group" key={group.title}>
          <div className="setting_label">{group.title}</div>
          {(group.options || []).map((option) => (
            <label className="setting_field setting_check" key={option}>
              <input type="checkbox" checked={!!values[option]} onChange={(e) => updateValue(option, e.target.checked)} />
              <span className="setting_label setting_option_label">{option}</span>
            </label>
          ))}
        </section>
      ))}
      {(settings.text_fields || []).filter(visible).map((field) => (
        <label className="setting_field" key={field.key}>
          <span className="setting_label">{field.label || field.key}</span>
          <input className="setting_input tui_setting_input" type="text" placeholder={field.placeholder || ""} value={textValues[field.key] || ""} onChange={(e) => updateText(field.key, e.target.value)} />
        </label>
      ))}
    </div>
  )
}

function AnimeSettingsPanel({ settings, onChange }) {
  const values = settings.values || {}
  const textValues = settings.text_values || {}
  const updateValues = (nextValues) => onChange({ ...settings, values: { ...values, ...nextValues } })
  const updateRange = (episode_range) => onChange({
    ...settings,
    text_values: { ...textValues, episode_range },
  })

  return (
    <div className="anime_settings anime_settings_panel">
      <label className="setting_field">
        <span className="setting_label setting_label_line">
          Quality <SettingTip text="Preferred video quality for the downloaded episode." />
        </span>
        <select
          className="setting_select anime_setting_select"
          value={values["720p"] ? "720p" : "1080p"}
          onChange={(e) => updateValues({ "720p": e.target.value === "720p", "1080p": e.target.value === "1080p" })}
        >
          <option value="1080p">1080p</option>
          <option value="720p">720p</option>
        </select>
      </label>

      <label className="setting_field">
        <span className="setting_label setting_label_line">
          Sub / Dub <SettingTip text="Choose dubbed audio or the original Japanese audio." />
        </span>
        <select
          className="setting_select anime_setting_select"
          value={values.dub ? "dub" : "sub"}
          onChange={(e) => updateValues({ dub: e.target.value === "dub" })}
        >
          <option value="dub">Dub</option>
          <option value="sub">Sub</option>
        </select>
      </label>

      <label className="setting_field">
        <span className="setting_label setting_label_line">
          Episode selection <SettingTip text="Use ani-cli’s default selection or provide a specific episode or range." />
        </span>
        <select
          className="setting_select anime_setting_select"
          value={values.episode ? "range" : "default"}
          onChange={(e) => updateValues({ episode: e.target.value === "range" })}
        >
          <option value="default">Default selection</option>
          <option value="range">Specific episode range</option>
        </select>
      </label>

      {values.episode && (
        <label className="setting_field">
          <span className="setting_label setting_label_line">
            Episode range <SettingTip text="Enter one episode (for example 7) or a range (for example 1-12)." />
          </span>
          <input
            className="setting_input anime_setting_input"
            type="text"
            placeholder="e.g. 1-12 or 7"
            value={textValues.episode_range || ""}
            onChange={(e) => updateRange(e.target.value)}
          />
        </label>
      )}
    </div>
  )
}

function SettingTip({ text }) {
  return (
    <button className="setting_info" type="button" title={text} aria-label={`Tip: ${text}`} onClick={(e) => e.preventDefault()}>
      i
    </button>
  )
}
