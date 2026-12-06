declare global {
  interface Window {
    LIVERIES_CSS_URL?: string;
  }
}

const requested = new Set<number>();
let pending: number[] = [];

function flush() {
  const ids = pending.sort((a, b) => a - b);
  pending = [];
  const link = document.createElement("link");
  link.rel = "stylesheet";
  link.href = `${window.LIVERIES_CSS_URL}?ids=${ids.join(",")}`;
  document.head.appendChild(link);
}

// batch every livery the markers in one render need into one stylesheet request
export function loadLivery(id: number) {
  if (!window.LIVERIES_CSS_URL || requested.has(id)) {
    return;
  }
  requested.add(id);
  pending.push(id);
  if (pending.length === 1) {
    window.setTimeout(flush);
  }
}
