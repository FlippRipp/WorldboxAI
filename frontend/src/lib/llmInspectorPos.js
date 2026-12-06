export const EDGE_MARGIN = 8;
export const DEFAULT_BTN_WIDTH = 64;
export const DEFAULT_BTN_HEIGHT = 36;
export const MIN_TOP_CLEARANCE = 60;
export const MOBILE_BREAKPOINT = 1024;

/**
 * Clamp floating inspector button right/bottom offsets so the button stays
 * inside the current viewport.
 */
export function clampInspectorPosition(
  pos,
  viewportWidth,
  viewportHeight,
  btnWidth = DEFAULT_BTN_WIDTH,
  btnHeight = DEFAULT_BTN_HEIGHT,
) {
  const w = Number.isFinite(btnWidth) && btnWidth > 0 ? btnWidth : DEFAULT_BTN_WIDTH;
  const h = Number.isFinite(btnHeight) && btnHeight > 0 ? btnHeight : DEFAULT_BTN_HEIGHT;
  const maxX = Math.max(EDGE_MARGIN, viewportWidth - w - EDGE_MARGIN);
  const maxY = Math.max(EDGE_MARGIN, viewportHeight - Math.max(MIN_TOP_CLEARANCE, h + 24));
  return {
    x: Math.max(EDGE_MARGIN, Math.min(maxX, pos.x)),
    y: Math.max(EDGE_MARGIN, Math.min(maxY, pos.y)),
  };
}

/**
 * Compute the default right/bottom offset, lifted above the composer bar on
 * narrow viewports.
 */
export function defaultInspectorPosition(viewportWidth, viewportHeight) {
  return clampInspectorPosition(
    { x: 16, y: viewportWidth < MOBILE_BREAKPOINT ? 80 : 16 },
    viewportWidth,
    viewportHeight,
  );
}

/**
 * Parse a persisted position JSON string and clamp it to the viewport, falling
 * back to the viewport-aware default when missing or invalid.
 */
export function parseSavedInspectorPosition(raw, viewportWidth, viewportHeight) {
  if (raw) {
    try {
      const p = JSON.parse(raw);
      if (p && typeof p === 'object' && Number.isFinite(p.x) && Number.isFinite(p.y)) {
        return clampInspectorPosition(p, viewportWidth, viewportHeight);
      }
    } catch {
      // Ignore malformed stored coordinates and use the default position.
    }
  }
  return defaultInspectorPosition(viewportWidth, viewportHeight);
}
