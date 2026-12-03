import { act, cleanup, renderHook } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'

import { useStickyPromptClip } from './use-sticky-prompt-clip'

const rect = (top: number, height: number) => ({ top, bottom: top + height, height }) as DOMRect

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

it('clips only visible covered siblings, follows resize, and releases styles and observers on hide', () => {
  const viewport = window.document.createElement('div')
  const content = window.document.createElement('div')
  viewport.append(content)
  vi.spyOn(viewport, 'getBoundingClientRect').mockReturnValue(rect(0, 500))

  const makeGroup = () => {
    const group = window.document.createElement('div')
    group.dataset.slot = 'aui_message-group'
    const editor = window.document.createElement('div')
    editor.style.display = 'contents'
    const prompt = window.document.createElement('div')
    prompt.dataset.slot = 'aui_user-message-root'
    prompt.style.top = '5px'
    const attachments = window.document.createElement('div')
    const reply = window.document.createElement('div')
    group.append(editor, reply)
    editor.append(prompt, attachments)
    content.append(group)

    return {
      group,
      prompt,
      attachments,
      reply,
      promptRect: vi.spyOn(prompt, 'getBoundingClientRect').mockReturnValue(rect(5, 60)),
      attachmentRect: vi.spyOn(attachments, 'getBoundingClientRect').mockReturnValue(rect(-50, 40)),
      replyRect: vi.spyOn(reply, 'getBoundingClientRect').mockReturnValue(rect(-10, 900))
    }
  }

  const visible = makeGroup()
  const skipped = makeGroup()
  vi.spyOn(visible.group, 'getBoundingClientRect').mockReturnValue(rect(0, 900))
  vi.spyOn(skipped.group, 'getBoundingClientRect').mockReturnValue(rect(900, 900))
  let intersection: IntersectionObserverCallback
  let resize: ResizeObserverCallback
  let frame: FrameRequestCallback | undefined
  const disconnect = vi.fn()
  const observe = vi.fn()
  vi.stubGlobal(
    'IntersectionObserver',
    class {
      constructor(callback: IntersectionObserverCallback) {
        intersection = callback
      }
      observe = observe
      disconnect = disconnect
    }
  )
  vi.stubGlobal(
    'ResizeObserver',
    class {
      constructor(callback: ResizeObserverCallback) {
        resize = callback
      }
      observe() {}
      unobserve() {}
      disconnect = disconnect
    }
  )
  vi.stubGlobal('requestAnimationFrame', (callback: FrameRequestCallback) => {
    frame = callback

    return 1
  })
  vi.stubGlobal('cancelAnimationFrame', () => {
    frame = undefined
  })

  const flush = () =>
    act(() => {
      const run = frame
      frame = undefined
      run?.(0)
    })

  const options = {
    scrollRef: { current: viewport },
    contentRef: { current: content },
    paneVisible: true,
    rows: 'initial'
  }

  const { rerender } = renderHook(props => useStickyPromptClip(props), { initialProps: options })
  expect(observe).toHaveBeenCalledWith(skipped.group)
  act(() =>
    intersection(
      [
        {
          target: visible.group,
          isIntersecting: true,
          intersectionRatio: 1,
          boundingClientRect: rect(0, 900),
          intersectionRect: rect(0, 500),
          rootBounds: rect(0, 500),
          time: 0
        }
      ],
      {} as IntersectionObserver
    )
  )
  flush()
  expect(visible.reply.style.getPropertyValue('--sticky-prompt-clip')).toBe('75px')
  expect(visible.attachments.style.getPropertyValue('--sticky-prompt-clip')).toBe('40px')
  expect(visible.prompt.hasAttribute('data-sticky-prompt-clip')).toBe(false)
  expect(skipped.promptRect).not.toHaveBeenCalled()
  expect(skipped.replyRect).not.toHaveBeenCalled()

  // A new message or backfill changes rows while the same prompt is pinned.
  // Its existing mask must survive the commit, before any observer/rAF delivery.
  rerender({ ...options, rows: 'appended' })
  expect(visible.reply.style.getPropertyValue('--sticky-prompt-clip')).toBe('75px')
  expect(disconnect).not.toHaveBeenCalled()

  visible.promptRect.mockReturnValue(rect(5, 120))
  act(() => resize([], {} as ResizeObserver))
  flush()
  expect(visible.reply.style.getPropertyValue('--sticky-prompt-clip')).toBe('135px')

  visible.promptRect.mockReturnValue(rect(80, 120))
  act(() => viewport.dispatchEvent(new Event('scroll')))
  flush()
  expect(visible.reply.hasAttribute('data-sticky-prompt-clip')).toBe(false)
  expect(visible.attachments.hasAttribute('data-sticky-prompt-clip')).toBe(false)

  visible.promptRect.mockReturnValue(rect(5, 120))
  act(() => viewport.dispatchEvent(new Event('scroll')))
  flush()
  expect(visible.reply.hasAttribute('data-sticky-prompt-clip')).toBe(true)
  rerender({ ...options, paneVisible: false })
  expect(visible.reply.style.getPropertyValue('--sticky-prompt-clip')).toBe('')
  expect(disconnect).toHaveBeenCalledTimes(2)
})

function setupStubbedClipTest(viewportHeight = 600) {
  const viewport = window.document.createElement('div')
  const content = window.document.createElement('div')
  viewport.append(content)
  vi.spyOn(viewport, 'getBoundingClientRect').mockReturnValue(rect(0, viewportHeight))

  let intersection: IntersectionObserverCallback | undefined
  vi.stubGlobal(
    'IntersectionObserver',
    class {
      constructor(callback: IntersectionObserverCallback) {
        intersection = callback
      }
      observe() {}
      disconnect() {}
    }
  )
  vi.stubGlobal(
    'ResizeObserver',
    class {
      observe() {}
      unobserve() {}
      disconnect() {}
    }
  )
  vi.stubGlobal('requestAnimationFrame', (callback: FrameRequestCallback) => {
    callback(0)

    return 1
  })
  vi.stubGlobal('cancelAnimationFrame', () => {})

  return {
    content,
    triggerIntersection: (group: HTMLElement) =>
      act(() =>
        intersection?.(
          [
            {
              target: group,
              isIntersecting: true,
              intersectionRatio: 1,
              boundingClientRect: group.getBoundingClientRect(),
              intersectionRect: rect(0, viewportHeight),
              rootBounds: rect(0, viewportHeight),
              time: 0
            }
          ],
          {} as IntersectionObserver
        )
      ),
    viewport
  }
}

it('recurses into aui_response-group so long multi-message turns never clip the whole wrapper', () => {
  const { viewport, content, triggerIntersection } = setupStubbedClipTest()
  const group = window.document.createElement('div')
  group.dataset.slot = 'aui_message-group'
  const prompt = window.document.createElement('div')
  prompt.dataset.slot = 'aui_user-message-root'
  prompt.style.top = '4px'
  const responseGroup = window.document.createElement('div')
  responseGroup.dataset.slot = 'aui_response-group'

  const scrolledOffRow = window.document.createElement('div')
  const straddlingRow = window.document.createElement('div')
  const belowRow = window.document.createElement('div')
  responseGroup.append(scrolledOffRow, straddlingRow, belowRow)
  group.append(prompt, responseGroup)
  content.append(group)

  vi.spyOn(group, 'getBoundingClientRect').mockReturnValue(rect(-15000, 20000))
  vi.spyOn(prompt, 'getBoundingClientRect').mockReturnValue(rect(4, 60))
  vi.spyOn(responseGroup, 'getBoundingClientRect').mockReturnValue(rect(-14930, 19930))
  vi.spyOn(scrolledOffRow, 'getBoundingClientRect').mockReturnValue(rect(-14930, 14800))
  vi.spyOn(straddlingRow, 'getBoundingClientRect').mockReturnValue(rect(-130, 300))
  vi.spyOn(belowRow, 'getBoundingClientRect').mockReturnValue(rect(180, 300))

  renderHook(() =>
    useStickyPromptClip({ contentRef: { current: content }, scrollRef: { current: viewport }, paneVisible: true, rows: 'long' })
  )
  triggerIntersection(group)

  expect(responseGroup.hasAttribute('data-sticky-prompt-clip')).toBe(false)
  expect(scrolledOffRow.hasAttribute('data-sticky-prompt-clip')).toBe(false)
  expect(belowRow.hasAttribute('data-sticky-prompt-clip')).toBe(false)
  // exclusionBottom = 4 + 60 = 64; straddlingRow top = -130 -> inset = 194px
  expect(straddlingRow.style.getPropertyValue('--sticky-prompt-clip')).toBe('194px')
})

it('recurses into tall single assistant message containers exceeding MAX_CLIP_HOST_HEIGHT', () => {
  const { viewport, content, triggerIntersection } = setupStubbedClipTest()
  const group = window.document.createElement('div')
  group.dataset.slot = 'aui_message-group'
  const prompt = window.document.createElement('div')
  prompt.dataset.slot = 'aui_user-message-root'
  prompt.style.top = '0px'
  const tallReply = window.document.createElement('div')
  const toolBlockTop = window.document.createElement('div')
  const toolBlockMid = window.document.createElement('div')
  tallReply.append(toolBlockTop, toolBlockMid)
  group.append(prompt, tallReply)
  content.append(group)

  vi.spyOn(group, 'getBoundingClientRect').mockReturnValue(rect(-8000, 12000))
  vi.spyOn(prompt, 'getBoundingClientRect').mockReturnValue(rect(0, 50))
  vi.spyOn(tallReply, 'getBoundingClientRect').mockReturnValue(rect(-7950, 11950))
  vi.spyOn(toolBlockTop, 'getBoundingClientRect').mockReturnValue(rect(-7950, 7900))
  vi.spyOn(toolBlockMid, 'getBoundingClientRect').mockReturnValue(rect(-50, 400))

  renderHook(() =>
    useStickyPromptClip({ contentRef: { current: content }, scrollRef: { current: viewport }, paneVisible: true, rows: 'tall' })
  )
  triggerIntersection(group)

  expect(tallReply.hasAttribute('data-sticky-prompt-clip')).toBe(false)
  expect(toolBlockTop.hasAttribute('data-sticky-prompt-clip')).toBe(false)
  expect(toolBlockMid.style.getPropertyValue('--sticky-prompt-clip')).toBe('100px')
})

it('skips clipping an unsplittable giant leaf exceeding safe GPU texture bounds', () => {
  const { viewport, content, triggerIntersection } = setupStubbedClipTest()
  const group = window.document.createElement('div')
  group.dataset.slot = 'aui_message-group'
  const prompt = window.document.createElement('div')
  prompt.dataset.slot = 'aui_user-message-root'
  prompt.style.top = '0px'
  const hugeLeaf = window.document.createElement('pre')
  group.append(prompt, hugeLeaf)
  content.append(group)

  vi.spyOn(group, 'getBoundingClientRect').mockReturnValue(rect(-5000, 9050))
  vi.spyOn(prompt, 'getBoundingClientRect').mockReturnValue(rect(0, 50))
  vi.spyOn(hugeLeaf, 'getBoundingClientRect').mockReturnValue(rect(-4950, 9000))

  renderHook(() =>
    useStickyPromptClip({ contentRef: { current: content }, scrollRef: { current: viewport }, paneVisible: true, rows: 'leaf' })
  )
  triggerIntersection(group)

  expect(hugeLeaf.hasAttribute('data-sticky-prompt-clip')).toBe(false)
})
