/**
 * Copy plain text to the clipboard.
 * Uses the async Clipboard API when available, falling back to a temporary
 * textarea + execCommand('copy') for non-HTTPS origins (e.g. LAN / mobile).
 * Returns true if the copy succeeded, false otherwise.
 */
export async function copyTextToClipboard(text, env = globalThis) {
  const str = String(text ?? '');
  const nav = env?.navigator;
  if (nav?.clipboard?.writeText) {
    try {
      await nav.clipboard.writeText(str);
      return true;
    } catch {
      // Fall through to execCommand fallback (e.g. insecure context or denied permission).
    }
  }

  const doc = env?.document;
  if (!doc?.createElement || !doc.body || typeof doc.execCommand !== 'function') {
    return false;
  }

  const textarea = doc.createElement('textarea');
  textarea.value = str;
  textarea.setAttribute?.('readonly', '');
  textarea.style.position = 'fixed';
  textarea.style.top = '-9999px';
  textarea.style.left = '-9999px';
  textarea.style.opacity = '0';
  doc.body.appendChild(textarea);
  try {
    textarea.focus?.();
    textarea.select?.();
    textarea.setSelectionRange?.(0, str.length);
    return Boolean(doc.execCommand('copy'));
  } catch {
    return false;
  } finally {
    doc.body.removeChild(textarea);
  }
}
