'use client'

import type { RefObject } from 'react'
import { canApprove } from '@/keys'
import type { EscrowAction } from '@/types'

// PRD-specified colors: CRITICAL=Red, HIGH=Amber, MEDIUM=Blue, LOW=Blue
const RISK_BADGE: Record<string, string> = {
  CRITICAL: 'border-red-700 bg-red-950 text-red-300',
  HIGH:     'border-amber-600 bg-amber-950 text-amber-300',
  MEDIUM:   'border-blue-700 bg-blue-950 text-blue-300',
  LOW:      'border-blue-800 bg-blue-950 text-blue-400',
}

const CATEGORY_COLOR: Record<string, string> = {
  DATABASE:      'text-blue-400',
  DESTRUCTIVE:   'text-red-400',
  SENSITIVE:     'text-orange-400',
  NETWORK:       'text-cyan-400',
  FINANCIAL:     'text-amber-400',
  COMMUNICATION: 'text-purple-400',
  SYSTEM:        'text-red-400',
  GENERIC_WRITE: 'text-gray-400',
  READ:          'text-green-400',
}

// Long lines wrap: nothing of the call may lie out of sight to the right.
const INPUT_BOX =
  'mt-2 max-h-96 bg-gray-950 border border-gray-800 rounded-lg p-3 overflow-auto text-gray-300 leading-relaxed whitespace-pre-wrap break-words'

function relTime(iso: string): string {
  const s = Math.floor((Date.now() - new Date(iso).getTime()) / 1000)
  if (s < 5)    return 'just now'
  if (s < 60)   return `${s}s ago`
  if (s < 3600) return `${Math.floor(s / 60)}m ago`
  return new Date(iso).toLocaleTimeString()
}

interface Props {
  action: EscrowAction
  isSelected: boolean
  isRejecting: boolean
  rejectReason: string
  rejectInputRef?: RefObject<HTMLInputElement | null>
  onSelect: () => void
  onApprove: () => void
  onRejectStart: () => void
  onRejectConfirm: (reason: string) => void
  onRejectCancel: () => void
  onRejectReasonChange: (val: string) => void
}

export default function ActionCard({
  action, isSelected, isRejecting, rejectReason, rejectInputRef,
  onSelect, onApprove, onRejectStart, onRejectConfirm, onRejectCancel, onRejectReasonChange,
}: Props) {
  const riskCls = RISK_BADGE[action.risk_level] ?? 'border-gray-700 bg-gray-900 text-gray-300'
  const catCls  = CATEGORY_COLOR[action.category] ?? 'text-gray-400'
  const shown   = action.shown

  return (
    <div
      id={`card-${action.id}`}
      onClick={onSelect}
      className={[
        'fade-in border rounded-xl p-5 space-y-4 cursor-pointer transition-all',
        isSelected
          ? 'border-indigo-500 ring-1 ring-indigo-500/30 bg-gray-900'
          : 'border-gray-800 bg-gray-900 hover:border-gray-700',
      ].join(' ')}
    >
      {/* Title row */}
      <div className="flex items-start justify-between gap-3">
        <div className="space-y-1 min-w-0">
          <div className="flex flex-wrap items-center gap-2">
            <span className="font-semibold text-white min-w-0 break-words">{shown?.tool_name}</span>
            <span className={`inline-block border text-xs font-bold px-2 py-0.5 rounded ${riskCls}`}>
              {action.risk_level}
            </span>
            <span className={`text-xs ${catCls}`}>{action.category}</span>
          </div>
          <p className="text-xs text-gray-400">
            {action.submitted_by && (
              <>asked by <span className="font-mono text-gray-300">{action.submitted_by}</span>, </>
            )}
            {relTime(action.created_at)}
          </p>
          {action.hold_rule && (
            <p className="text-xs text-gray-400">
              held by the rule <span className="font-mono text-gray-300">{action.hold_rule}</span>
            </p>
          )}
        </div>
        {isSelected && (
          <span className="shrink-0 text-xs text-indigo-400 font-medium">selected</span>
        )}
      </div>

      {action.problem && (
        <p role="alert" className="text-sm text-red-300 bg-red-950 border border-red-700 rounded-lg p-3">
          Do not rely on what is shown here: {action.problem}. It cannot be approved.
          Find out who can change the database.
        </p>
      )}

      {action.own_call && !action.problem && (
        <p className="text-sm text-amber-300 bg-amber-950 border border-amber-600 rounded-lg p-3">
          This call was sent under your own name. Somebody else has to approve it.
        </p>
      )}

      {/* Agent reason */}
      {action.reason && action.reason !== 'No justification provided by agent.' && (
        <p className="text-sm text-gray-300 italic border-l-2 border-gray-700 pl-3">
          &ldquo;{shown?.reason}&rdquo;
        </p>
      )}

      {/* Open from the start: an approval is for exactly this input, so it must be in sight */}
      <details open className="group text-xs">
        <summary className="cursor-pointer select-none text-gray-400 hover:text-gray-300 transition-colors list-none flex items-center gap-1">
          <svg className="w-3 h-3 transition-transform group-open:rotate-90" fill="currentColor" viewBox="0 0 20 20">
            <path fillRule="evenodd" clipRule="evenodd"
              d="M7.293 4.293a1 1 0 011.414 0l5 5a1 1 0 010 1.414l-5 5a1 1 0 01-1.414-1.414L11.586 10 7.293 5.707a1 1 0 010-1.414z" />
          </svg>
          Arguments
        </summary>
        <pre className={INPUT_BOX}>{shown?.arguments}</pre>
      </details>

      {shown?.extra_inputs && (
        <div className="text-xs text-gray-400">
          Also sent with this call, outside the arguments
          <pre className={INPUT_BOX}>{shown.extra_inputs}</pre>
        </div>
      )}

      {/* Approve / Reject controls */}
      <div className="flex items-center gap-3 pt-1">
        <button
          onClick={(e) => { e.stopPropagation(); onApprove() }}
          disabled={!canApprove(action)}
          className="flex items-center gap-1.5 px-4 py-2 bg-green-800 hover:bg-green-700 active:bg-green-900 text-green-100 text-sm rounded-lg font-medium transition-colors disabled:opacity-40 disabled:pointer-events-none"
        >
          Approve
          <kbd className="opacity-50 text-xs font-mono bg-green-900 px-1 rounded">J</kbd>
        </button>

        {!isRejecting ? (
          <button
            onClick={(e) => { e.stopPropagation(); onRejectStart() }}
            className="flex items-center gap-1.5 px-4 py-2 bg-red-900 hover:bg-red-800 active:bg-red-950 text-red-200 text-sm rounded-lg font-medium transition-colors"
          >
            Reject
            <kbd className="opacity-50 text-xs font-mono bg-red-950 px-1 rounded">K</kbd>
          </button>
        ) : (
          <div className="flex flex-1 items-center gap-2" onClick={(e) => e.stopPropagation()}>
            <input
              ref={rejectInputRef}
              type="text"
              value={rejectReason}
              onChange={(e) => onRejectReasonChange(e.target.value)}
              placeholder="Reason (optional)"
              className="flex-1 bg-gray-800 border border-gray-700 rounded-lg px-3 py-2 text-sm text-white placeholder-gray-500 focus:outline-none focus:border-red-500 transition-colors"
              onKeyDown={(e) => {
                if (e.key === 'Enter')  onRejectConfirm(rejectReason)
                if (e.key === 'Escape') onRejectCancel()
              }}
            />
            <button
              onClick={() => onRejectConfirm(rejectReason)}
              className="px-3 py-2 bg-red-700 hover:bg-red-600 text-white text-sm rounded-lg font-medium transition-colors"
            >
              Confirm
            </button>
            <button
              onClick={onRejectCancel}
              className="px-3 py-2 bg-gray-700 hover:bg-gray-600 text-white text-sm rounded-lg font-medium transition-colors"
            >
              ✕
            </button>
          </div>
        )}
      </div>
    </div>
  )
}
