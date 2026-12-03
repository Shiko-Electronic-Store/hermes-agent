import { useEffect, useRef } from 'react'

import { browserBootstrap, endpointUrl } from '@/lib/browser-transport'
import { isBrowserHostedDesktop } from '@/lib/platform'

export const WEBAPP_AUTO_RELOAD_HASH_KEY = 'hermes.webappAutoReloadedHash'

const STATUS_POLL_INTERVAL_MS = 15_000
const DRAFT_WAIT_POLL_MS = 2_000

interface ReloadState {
  bootHash: string | null
  checking: boolean
  pendingHash: string | null
  reloaded: boolean
}

export interface WebappAutoReloadOptions {
  /** Gateway websocket readiness flag (`gatewayState === 'open'`). */
  gatewayOpen?: boolean
  /** Injectable predicate for tests. */
  isBrowserHosted?: () => boolean
  /** Injectable fetch implementation for tests. */
  fetchImpl?: typeof fetch
  /** Injectable reload trigger for tests. */
  reloadImpl?: () => void
  /** Injectable status poll interval in ms for tests. */
  pollIntervalMs?: number
  /** Injectable draft-drain poll interval in ms for tests. */
  draftPollMs?: number
}

/** True when any visible editable composer/input holds unsent user text. */
export function hasUnsentComposerDraft(): boolean {
  if (typeof globalThis.document === 'undefined') {
    return false
  }

  const textareas = globalThis.document.querySelectorAll<HTMLTextAreaElement>('textarea')

  for (const el of textareas) {
    if (el.value.trim().length > 0 && el.getClientRects().length > 0) {
      return true
    }
  }

  const editables = globalThis.document.querySelectorAll<HTMLElement>('[contenteditable="true"]')

  for (const el of editables) {
    if ((el.textContent ?? '').trim().length > 0 && el.getClientRects().length > 0) {
      return true
    }
  }

  return false
}

function readReloadedHash(): string | null {
  try {
    return globalThis.sessionStorage?.getItem(WEBAPP_AUTO_RELOAD_HASH_KEY) ?? null
  } catch {
    return null
  }
}

function writeReloadedHash(hash: string): void {
  try {
    globalThis.sessionStorage?.setItem(WEBAPP_AUTO_RELOAD_HASH_KEY, hash)
  } catch {
    // Ignore storage unavailability (private browsing / restricted storage).
  }
}

function defaultReload(): void {
  globalThis.window?.location?.reload()
}

/**
 * In browser-hosted Webapp tabs, watches `/api/status`'s `webapp_output_hash` and reloads
 * cleanly once a newly built frontend lands on the server (skipping only if an unsent
 * composer draft is active, until cleared).
 */
export function useWebappAutoReload(options: WebappAutoReloadOptions = {}): void {
  const {
    gatewayOpen = false,
    isBrowserHosted = isBrowserHostedDesktop,
    fetchImpl,
    reloadImpl = defaultReload,
    pollIntervalMs = STATUS_POLL_INTERVAL_MS,
    draftPollMs = DRAFT_WAIT_POLL_MS
  } = options

  const stateRef = useRef<ReloadState>({
    bootHash: null,
    checking: false,
    pendingHash: null,
    reloaded: false
  })

  useEffect(() => {
    if (!isBrowserHosted()) {
      return
    }

    const doFetch = fetchImpl ?? (typeof globalThis.fetch === 'function' ? globalThis.fetch.bind(globalThis) : null)

    if (!doFetch) {
      return
    }

    let cancelled = false
    let draftTimer: number | null = null

    const clearDraftWait = () => {
      if (draftTimer !== null) {
        globalThis.window.clearInterval(draftTimer)
        draftTimer = null
      }
    }

    const tryApplyPendingReload = () => {
      if (cancelled || stateRef.current.reloaded) {
        return
      }

      const targetHash = stateRef.current.pendingHash

      if (!targetHash) {
        clearDraftWait()

        return
      }

      if (readReloadedHash() === targetHash) {
        stateRef.current.pendingHash = null
        clearDraftWait()

        return
      }

      if (hasUnsentComposerDraft()) {
        return
      }

      stateRef.current.reloaded = true
      stateRef.current.pendingHash = null
      clearDraftWait()
      writeReloadedHash(targetHash)
      reloadImpl()
    }

    const armDraftWait = (nextHash: string) => {
      stateRef.current.pendingHash = nextHash
      tryApplyPendingReload()

      if (stateRef.current.pendingHash && draftTimer === null) {
        draftTimer = globalThis.window.setInterval(tryApplyPendingReload, draftPollMs)
      }
    }

    const checkStatus = async () => {
      if (cancelled || stateRef.current.reloaded || stateRef.current.checking) {
        return
      }

      stateRef.current.checking = true

      try {
        const basePath = browserBootstrap()?.basePath ?? ''
        const statusUrl = endpointUrl('/api/status', basePath).toString()

        const response = await doFetch(statusUrl, {
          cache: 'no-store',
          credentials: 'same-origin'
        })

        if (!response.ok || cancelled) {
          return
        }

        const payload = (await response.json()) as { webapp_output_hash?: unknown }

        const nextHash =
          typeof payload?.webapp_output_hash === 'string' && payload.webapp_output_hash.trim()
            ? payload.webapp_output_hash.trim()
            : null

        if (!nextHash) {
          return
        }

        if (stateRef.current.bootHash === null) {
          stateRef.current.bootHash = nextHash

          return
        }

        if (nextHash !== stateRef.current.bootHash) {
          armDraftWait(nextHash)
        }
      } catch {
        // Ignore transient network errors while gateway is restarting.
      } finally {
        stateRef.current.checking = false
      }
    }

    void checkStatus()

    const onVisibilityChange = () => {
      if (globalThis.document?.visibilityState === 'visible') {
        void checkStatus()
      }
    }

    const onOnline = () => {
      void checkStatus()
    }

    const onInput = () => {
      if (stateRef.current.pendingHash) {
        tryApplyPendingReload()
      }
    }

    globalThis.document?.addEventListener('visibilitychange', onVisibilityChange)
    globalThis.document?.addEventListener('input', onInput)
    globalThis.window?.addEventListener('online', onOnline)

    const statusTimer = globalThis.window.setInterval(() => {
      if (globalThis.document?.visibilityState === 'visible') {
        void checkStatus()
      }
    }, pollIntervalMs)

    return () => {
      cancelled = true
      clearDraftWait()
      globalThis.window.clearInterval(statusTimer)
      globalThis.document?.removeEventListener('visibilitychange', onVisibilityChange)
      globalThis.document?.removeEventListener('input', onInput)
      globalThis.window?.removeEventListener('online', onOnline)
    }
  }, [draftPollMs, fetchImpl, gatewayOpen, isBrowserHosted, pollIntervalMs, reloadImpl])
}
