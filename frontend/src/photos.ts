// Member-photo helpers shared by the registration form and the profile
// page. The photo is cropped to a square client-side (PhotoCropModal); the
// registration form then sends it inline as a base64 data URL (issue #165),
// so the crop is capped at a modest size there. The backend re-encodes and
// strips metadata regardless (see services/photos.py).

export const ACCEPTED_PHOTO_TYPES = 'image/jpeg,image/png,image/webp,image/gif'
// Longest edge of the square crop. Matches the backend's cap (MAX_EDGE in
// services/photos.py); the website resizes to 600px wide for its cards, so
// this keeps headroom for high-density screens. A 1024px JPEG is well
// under the registration form's inline limit.
export const PHOTO_EDGE = 1024

export const blobToDataUrl = (blob: Blob): Promise<string> =>
  new Promise((resolve, reject) => {
    const reader = new FileReader()
    reader.onload = () => resolve(String(reader.result))
    reader.onerror = () => reject(reader.error ?? new Error('Could not read the file'))
    reader.readAsDataURL(blob)
  })
