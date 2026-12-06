import { Button, Group, Modal, Slider, Stack, Text } from '@mantine/core'
import { useCallback, useEffect, useRef, useState } from 'react'

// Square crop of a member photo before upload. The picked image can be
// dragged and zoomed inside a square viewport, with two guides for where the
// photo is seen: a circle for the round avatars used across this app, and a
// horizontal band for the muoncollider.us People page, whose member cards
// show the photo as a full-width strip of fixed height (cover-scaled and
// centred), so only the middle of the square survives there. The result is
// a square JPEG with the longest edge capped at `maxEdge`.

const VIEWPORT = 320
const MAX_ZOOM = 4
const JPEG_QUALITY = 0.92
// Fraction of the square's height the website card shows: its strip is
// 120px tall on cards about 260px wide (the four-column layout), the
// tightest of the layouts in use.
const WEBSITE_BAND = 120 / 260

interface Props {
  file: File | null
  maxEdge?: number
  onCancel: () => void
  onDone: (blob: Blob) => void
}

type Source = ImageBitmap | HTMLImageElement

const loadSource = async (file: File): Promise<Source> => {
  // createImageBitmap honours the EXIF orientation; fall back to an <img>
  // for browsers without it.
  if (typeof createImageBitmap === 'function') {
    try {
      return await createImageBitmap(file, { imageOrientation: 'from-image' })
    } catch {
      /* fall through */
    }
  }
  const url = URL.createObjectURL(file)
  try {
    return await new Promise<HTMLImageElement>((resolve, reject) => {
      const img = new Image()
      img.onload = () => resolve(img)
      img.onerror = () => reject(new Error('Could not decode the image'))
      img.src = url
    })
  } finally {
    // The <img> keeps its decoded pixels; the URL is only needed to load.
    setTimeout(() => URL.revokeObjectURL(url), 0)
  }
}

const clamp = (v: number, lo: number, hi: number) => Math.min(hi, Math.max(lo, v))

export default function PhotoCropModal({ file, maxEdge = 1024, onCancel, onDone }: Props) {
  const [source, setSource] = useState<Source | null>(null)
  const [error, setError] = useState<string | null>(null)
  // zoom 1 = the image just covers the square; offset = top-left of the
  // scaled image relative to the viewport, in viewport pixels.
  const [zoom, setZoom] = useState(1)
  const [offset, setOffset] = useState({ x: 0, y: 0 })
  const drag = useRef<{ x: number; y: number; ox: number; oy: number } | null>(null)
  const canvasRef = useRef<HTMLCanvasElement>(null)

  const width = source?.width ?? 1
  const height = source?.height ?? 1
  const baseScale = VIEWPORT / Math.min(width, height)
  const scale = baseScale * zoom
  const shownW = width * scale
  const shownH = height * scale

  const clampOffset = useCallback(
    (o: { x: number; y: number }, z = zoom) => {
      const s = baseScale * z
      return {
        x: clamp(o.x, VIEWPORT - width * s, 0),
        y: clamp(o.y, VIEWPORT - height * s, 0),
      }
    },
    [baseScale, width, height, zoom],
  )

  // Load the picked file, centred at zoom 1.
  useEffect(() => {
    if (!file) return
    let cancelled = false
    setSource(null)
    setError(null)
    setZoom(1)
    loadSource(file)
      .then((src) => {
        if (cancelled) return
        const s = VIEWPORT / Math.min(src.width, src.height)
        setOffset({ x: (VIEWPORT - src.width * s) / 2, y: (VIEWPORT - src.height * s) / 2 })
        setSource(src)
      })
      .catch((err) => !cancelled && setError(err.message || 'Could not read the photo'))
    return () => {
      cancelled = true
    }
  }, [file])

  // Draw the current view onto a canvas: the image source may be a bitmap
  // (EXIF-rotated), which an <img> cannot show, so the preview is a canvas.
  useEffect(() => {
    const canvas = canvasRef.current
    if (!canvas || !source) return
    const ctx = canvas.getContext('2d')
    if (!ctx) return
    ctx.fillStyle = '#fff'
    ctx.fillRect(0, 0, VIEWPORT, VIEWPORT)
    ctx.drawImage(source, offset.x, offset.y, shownW, shownH)
  }, [source, offset, shownW, shownH])

  const setZoomAround = (z: number, cx = VIEWPORT / 2, cy = VIEWPORT / 2) => {
    const nz = clamp(z, 1, MAX_ZOOM)
    const ratio = nz / zoom
    // Keep the point under (cx, cy) fixed while the scale changes.
    const next = { x: cx - (cx - offset.x) * ratio, y: cy - (cy - offset.y) * ratio }
    setZoom(nz)
    setOffset(clampOffset(next, nz))
  }

  const onPointerDown = (e: React.PointerEvent<HTMLCanvasElement>) => {
    e.currentTarget.setPointerCapture(e.pointerId)
    drag.current = { x: e.clientX, y: e.clientY, ox: offset.x, oy: offset.y }
  }
  const onPointerMove = (e: React.PointerEvent<HTMLCanvasElement>) => {
    if (!drag.current) return
    const d = drag.current
    setOffset(clampOffset({ x: d.ox + (e.clientX - d.x), y: d.oy + (e.clientY - d.y) }))
  }
  const onPointerUp = () => {
    drag.current = null
  }
  // Scrolling over the picture zooms it instead of the page: React's onWheel
  // is passive, so the listener is attached by hand to allow preventDefault.
  const zoomRef = useRef({ zoom, offset })
  zoomRef.current = { zoom, offset }
  useEffect(() => {
    const canvas = canvasRef.current
    if (!canvas) return
    const onWheel = (e: WheelEvent) => {
      e.preventDefault()
      const rect = canvas.getBoundingClientRect()
      const { zoom: z, offset: o } = zoomRef.current
      const nz = clamp(z * (e.deltaY < 0 ? 1.1 : 1 / 1.1), 1, MAX_ZOOM)
      const cx = e.clientX - rect.left
      const cy = e.clientY - rect.top
      const ratio = nz / z
      setZoom(nz)
      setOffset(clampOffset({ x: cx - (cx - o.x) * ratio, y: cy - (cy - o.y) * ratio }, nz))
    }
    canvas.addEventListener('wheel', onWheel, { passive: false })
    return () => canvas.removeEventListener('wheel', onWheel)
  }, [source, clampOffset])

  const finish = () => {
    if (!source) return
    // The square's position and size in source pixels.
    const side = VIEWPORT / scale
    const sx = -offset.x / scale
    const sy = -offset.y / scale
    const out = Math.max(1, Math.min(maxEdge, Math.round(side)))
    const canvas = document.createElement('canvas')
    canvas.width = out
    canvas.height = out
    const ctx = canvas.getContext('2d')
    if (!ctx) {
      setError('Could not crop the photo in this browser')
      return
    }
    ctx.fillStyle = '#fff' // flatten transparency before JPEG
    ctx.fillRect(0, 0, out, out)
    ctx.imageSmoothingQuality = 'high'
    ctx.drawImage(source, sx, sy, side, side, 0, 0, out, out)
    canvas.toBlob(
      (blob) => (blob ? onDone(blob) : setError('Could not crop the photo in this browser')),
      'image/jpeg',
      JPEG_QUALITY,
    )
  }

  const cropSide = source ? Math.round(VIEWPORT / scale) : 0

  return (
    <Modal opened={!!file} onClose={onCancel} title="Crop your photo" centered size="auto">
      <Stack align="center" gap="sm">
        <Text size="sm" c="dimmed" ta="center" maw={VIEWPORT}>
          Drag to reposition and use the slider (or scroll) to zoom. The circle is how the photo
          appears next to your name here; the band between the dashed lines is what the
          muoncollider.us People page shows, so keep your face inside both.
        </Text>
        <div
          style={{
            position: 'relative',
            width: VIEWPORT,
            height: VIEWPORT,
            overflow: 'hidden',
            borderRadius: 4,
            background: '#eee',
            touchAction: 'none',
            cursor: source ? 'grab' : 'default',
          }}
        >
          <canvas
            ref={canvasRef}
            width={VIEWPORT}
            height={VIEWPORT}
            style={{ display: 'block', width: VIEWPORT, height: VIEWPORT }}
            onPointerDown={onPointerDown}
            onPointerMove={onPointerMove}
            onPointerUp={onPointerUp}
            onPointerCancel={onPointerUp}
          />
          {/* Everything outside the circle is dimmed. */}
          <div
            style={{
              position: 'absolute',
              inset: 0,
              borderRadius: '50%',
              boxShadow: '0 0 0 9999px rgba(0, 0, 0, 0.4)',
              border: '2px solid rgba(255, 255, 255, 0.9)',
              pointerEvents: 'none',
            }}
          />
          {/* The website card's strip: the middle band of the square. */}
          <div
            style={{
              position: 'absolute',
              left: 0,
              right: 0,
              top: `${((1 - WEBSITE_BAND) / 2) * 100}%`,
              height: `${WEBSITE_BAND * 100}%`,
              borderTop: '2px dashed rgba(255, 220, 0, 0.95)',
              borderBottom: '2px dashed rgba(255, 220, 0, 0.95)',
              pointerEvents: 'none',
            }}
          >
            <span
              style={{
                position: 'absolute',
                right: 4,
                bottom: 2,
                fontSize: 10,
                color: 'rgba(255, 220, 0, 0.95)',
                textShadow: '0 0 2px #000',
              }}
            >
              website card
            </span>
          </div>
          {!source && !error && (
            <Text
              size="sm"
              c="dimmed"
              style={{ position: 'absolute', inset: 0, display: 'grid', placeItems: 'center' }}
            >
              Loading…
            </Text>
          )}
        </div>
        <Slider
          w={VIEWPORT}
          min={1}
          max={MAX_ZOOM}
          step={0.01}
          label={null}
          value={zoom}
          onChange={(z) => setZoomAround(z)}
          disabled={!source}
          aria-label="Zoom"
        />
        {error && (
          <Text size="sm" c="red">
            {error}
          </Text>
        )}
        {source && cropSide < 600 && (
          <Text size="xs" c="orange" ta="center" maw={VIEWPORT}>
            This crop is only {cropSide}px across and may look blurry on the public People
            page; zoom out or pick a larger photo if you can.
          </Text>
        )}
        <Group justify="flex-end" w="100%">
          <Button variant="default" onClick={onCancel}>
            Cancel
          </Button>
          <Button onClick={finish} disabled={!source}>
            Use this photo
          </Button>
        </Group>
      </Stack>
    </Modal>
  )
}
