import { act, renderHook } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { useWebappAutoReload, WEBAPP_AUTO_RELOAD_HASH_KEY } from './use-webapp-auto-reload'

function jsonStatusResponse(webappOutputHash: string | null): Response {
  const body = webappOutputHash ? { webapp_output_hash: webappOutputHash } : {}

  return new Response(JSON.stringify(body), {
    headers: { 'content-type': 'application/json' },
    status: 200
  })
}

async function flushAsyncEffects(): Promise<void> {
  await act(async () => {
    await Promise.resolve()
    await Promise.resolve()
  })
}

describe('useWebappAutoReload', () => {
  beforeEach(() => {
    globalThis.sessionStorage.clear()
    vi.useFakeTimers()
  })

  afterEach(() => {
    vi.useRealTimers()
    globalThis.document.body.replaceChildren()
  })

  it('does nothing when not running inside browser-hosted desktop', async () => {
    const fetchMock = vi.fn(async () => jsonStatusResponse('hash-a'))
    const reloadMock = vi.fn()

    renderHook(() =>
      useWebappAutoReload({
        fetchImpl: fetchMock,
        isBrowserHosted: () => false,
        reloadImpl: reloadMock
      })
    )

    await flushAsyncEffects()
    expect(fetchMock).not.toHaveBeenCalled()
    expect(reloadMock).not.toHaveBeenCalled()
  })

  it('captures the boot hash without reloading when unchanged', async () => {
    const fetchMock = vi.fn(async () => jsonStatusResponse('hash-a'))
    const reloadMock = vi.fn()

    renderHook(() =>
      useWebappAutoReload({
        fetchImpl: fetchMock,
        gatewayOpen: true,
        isBrowserHosted: () => true,
        pollIntervalMs: 5_000,
        reloadImpl: reloadMock
      })
    )

    await flushAsyncEffects()
    await act(async () => {
      await vi.advanceTimersByTimeAsync(5_000)
    })

    expect(fetchMock).toHaveBeenCalledTimes(2)
    expect(reloadMock).not.toHaveBeenCalled()
  })

  it('reloads immediately when webapp_output_hash changes and no draft is unsent', async () => {
    let currentHash = 'hash-a'
    const fetchMock = vi.fn(async () => jsonStatusResponse(currentHash))
    const reloadMock = vi.fn()

    const { rerender } = renderHook(
      ({ gatewayOpen }: { gatewayOpen: boolean }) =>
        useWebappAutoReload({
          fetchImpl: fetchMock,
          gatewayOpen,
          isBrowserHosted: () => true,
          reloadImpl: reloadMock
        }),
      { initialProps: { gatewayOpen: true } }
    )

    await flushAsyncEffects()
    expect(reloadMock).not.toHaveBeenCalled()

    currentHash = 'hash-b'
    rerender({ gatewayOpen: false })
    await flushAsyncEffects()

    expect(reloadMock).toHaveBeenCalledTimes(1)
    expect(globalThis.sessionStorage.getItem(WEBAPP_AUTO_RELOAD_HASH_KEY)).toBe('hash-b')
  })

  it('defers reload while a visible textarea has an unsent draft and reloads once cleared', async () => {
    let currentHash = 'hash-a'
    const fetchMock = vi.fn(async () => jsonStatusResponse(currentHash))
    const reloadMock = vi.fn()

    const textarea = globalThis.document.createElement('textarea')
    textarea.value = 'work in progress prompt'
    textarea.getClientRects = () =>
      [{ bottom: 20, height: 20, left: 0, right: 100, top: 0, width: 100 }] as unknown as DOMRectList
    globalThis.document.body.appendChild(textarea)

    renderHook(() =>
      useWebappAutoReload({
        draftPollMs: 1_000,
        fetchImpl: fetchMock,
        isBrowserHosted: () => true,
        pollIntervalMs: 5_000,
        reloadImpl: reloadMock
      })
    )

    await flushAsyncEffects()
    currentHash = 'hash-c'

    await act(async () => {
      await vi.advanceTimersByTimeAsync(5_000)
    })
    expect(reloadMock).not.toHaveBeenCalled()

    textarea.value = ''
    act(() => {
      textarea.dispatchEvent(new Event('input', { bubbles: true }))
    })

    expect(reloadMock).toHaveBeenCalledTimes(1)
    expect(globalThis.sessionStorage.getItem(WEBAPP_AUTO_RELOAD_HASH_KEY)).toBe('hash-c')
  })

  it('prevents reload loops if sessionStorage already recorded the target hash', async () => {
    let currentHash = 'hash-a'
    globalThis.sessionStorage.setItem(WEBAPP_AUTO_RELOAD_HASH_KEY, 'hash-loop')
    const fetchMock = vi.fn(async () => jsonStatusResponse(currentHash))
    const reloadMock = vi.fn()

    renderHook(() =>
      useWebappAutoReload({
        fetchImpl: fetchMock,
        isBrowserHosted: () => true,
        pollIntervalMs: 5_000,
        reloadImpl: reloadMock
      })
    )

    await flushAsyncEffects()
    currentHash = 'hash-loop'

    await act(async () => {
      await vi.advanceTimersByTimeAsync(5_000)
    })

    expect(reloadMock).not.toHaveBeenCalled()
  })
})
