import { useState, useEffect, useCallback } from 'react'
import { useNavigate } from 'react-router-dom'
import './index.css'

const OPTIONS = [
  "Audio",
  "Video",
  "Anime",
  "Images",
  "PDF",
  "Instagram",
  "Movie",
  "Manga",
]

export default function App() {
  const [selected, setSelected] = useState(0)
  const navigate = useNavigate()
  const handleSelect = useCallback((i) => {
    setSelected(i)
    navigate(`/${OPTIONS[i].toLowerCase()}`)
  }, [navigate])

  useEffect(() => {
    const onKey = (e) => {
      if (e.key === "ArrowUp") {
        e.preventDefault()
        setSelected((s) => (s - 1 + OPTIONS.length) % OPTIONS.length)
      } else if (e.key === "ArrowDown") {
        e.preventDefault()
        setSelected((s) => (s + 1) % OPTIONS.length)
      } else if (e.key === "Enter") {
        e.preventDefault()
        handleSelect(selected)
      } else if (e.key === "Escape" || (e.ctrlKey && e.key === "q")) {
        e.preventDefault()
      }
    }
    window.addEventListener("keydown", onKey)
    return () => window.removeEventListener("keydown", onKey)
  }, [selected, handleSelect])

  return (
    <div className="board">
      <div className="banner_panel">
        <div className="banner_box">
          <div className="banner">AXON</div>
        </div>
      </div>

      <div className="copyright">MAKWANA Ⓒ</div>

      <div className="menu" role="listbox">
        {OPTIONS.map((opt, i) => (
          <button
            key={opt}
            className={i === selected ? "active" : ""}
            onClick={() => handleSelect(i)}
          >
            {opt}
          </button>
        ))}
      </div>
    </div>
  )
}
