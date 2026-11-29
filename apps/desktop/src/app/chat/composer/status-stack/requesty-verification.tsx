import { map } from 'nanostores'
import { useState } from 'react'

import type { VerificationControlParams, VerificationControlResult } from '@hermes/shared/gateway-canonical'
import { $gateway } from '@/store/gateway'

const method = 'session.provider_verification.control'

export const $requestyVerificationCases = map<Record<string, string | undefined>>({})

export function RequestyVerification({ caseId, sessionId }: { caseId: string; sessionId: string }) {
  const [result, setResult] = useState<VerificationControlResult>()
  const [problem, setProblem] = useState('')
  const [pending, setPending] = useState(false)

  async function act(action: VerificationControlParams['action']) {
    setPending(true)
    setProblem('')
    try {
      const gateway = $gateway.get()
      if (!gateway) throw new Error('gateway unavailable')
      const state = await gateway.request<VerificationControlResult>(method, { action, case_id: caseId, session_id: sessionId }, 8000)
      if (state.case_id !== caseId || state.session_id !== sessionId || (action === 'pause' && state.paused !== true)) {
        throw new Error('unconfirmed result')
      }
      setResult(state)
    } catch (error) {
      setProblem(error instanceof Error && error.message.includes('gateway_changed')
        ? 'Pause unconfirmed; gateway changed' : 'Pause unconfirmed')
    } finally {
      setPending(false)
    }
  }

  return (
    <details data-testid="requesty-verification-panel">
      <summary>Requesty verification</summary>
      <p>Case {caseId} · Session {sessionId}</p>
      <button disabled={pending} onClick={() => void act('status')} type="button">Check status</button>
      <button disabled={pending || result?.paused === true} onClick={() => void act('pause')} type="button">Pause verification</button>
      <div role="status">
        {problem || (result && (result.paused ? 'Pause confirmed' : 'Not paused'))}
        {result && (!problem || 'receipt' in result) && (
          <p>{result.phase}{'receipt' in result && ` · Admission ${result.receipt.admission_id} · Submission ${result.receipt.submission_id} · ${result.receipt.status}`}
            {'trace' in result && result.trace && ` · Trace ${result.trace}`}
            {'outcome' in result && ` · ${result.outcome}`}
          </p>
        )}
      </div>
    </details>
  )
}
