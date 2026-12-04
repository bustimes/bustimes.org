import * as Sentry from "@sentry/browser";
import React from "react";
import { createRoot } from "react-dom/client";

import { ErrorBoundary } from "./LoadingSorry";

if (process.env.NODE_ENV === "production") {
  Sentry.init({
    dsn: "https://0d628b6fff45463bb803d045b99aa542@o55224.ingest.sentry.io/1379883",
    allowUrls: [/https:\/\/bustimes\.org\/static\//],
    ignoreErrors: [
      "Load failed",
      "AbortError: The user aborted a request.",
      "ownerDocument",
      // ads
      "Can't access contentWindow of an iframe",
      "Invalid state transition request!",
      "this._resizeCallback is not a function",
      "Analytics would be confused",
      "Blocked a restricted frame",
      "frameElement",
      "Root node not attached to document yet",
      // extensions
      "xbrowser is not defined",
      // GPU/browser
      "WebGL2 is required to display this map",
      "Could not compile fragment shader",
      "Program failed to link",
      "reading the Blob argument to createImageBitmap",
      "AJAXError: Failed to fetch",
      "NetworkError when attempting to fetch resource",
      /^Failed to fetch$/,
      "The operation was aborted",
      "Content-Length header of network response exceeds response Body",
      "Worker failed to load",
      "replaceChildren is not a function",
      "bindBufferBase is not a function",
      "is not a valid argument count for any overload",
    ],
    integrations: [
      Sentry.globalHandlersIntegration({
        onerror: false,
        onunhandledrejection: false,
      }),
    ],
    release: process.env.KAMAL_CONTAINER_NAME,
    dataCollection: { userInfo: false },
  });
}

export default function renderRoot(
  element: HTMLElement,
  children: React.ReactNode,
) {
  const root = createRoot(element);

  root.render(
    <React.StrictMode>
      <ErrorBoundary>{children}</ErrorBoundary>
    </React.StrictMode>,
  );
}
