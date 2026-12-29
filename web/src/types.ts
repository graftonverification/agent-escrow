export interface EscrowAction {
  id: string
  rpc_id: string
  tool_name: string
  category: string
  risk_level: 'CRITICAL' | 'HIGH' | 'MEDIUM' | 'LOW'
  reason: string | null
  // Only `shown` is for printing.  JavaScript rounds a long number in these two, and they can hold
  // characters that no page shows.
  raw_arguments: Record<string, unknown>
  extra_inputs?: Record<string, unknown>
  // For a call that waits: what is sent if it is approved, as text made by the server.
  // `extra_inputs` is everything outside the arguments, and empty for many calls.
  shown?: { tool_name: string; reason: string; arguments: string; extra_inputs: string }
  // The rule that held it. Absent when the name of the tool was enough.
  hold_rule?: string | null
  // Set when the stored call is not the one in the audit log: somebody changed the database.
  problem?: string | null
  // For a call that waits: it was sent with the key that asks, or with another one of the same name.
  own_call?: boolean
  status: string
  rejection_reason: string | null
  submitted_by: string | null
  resolved_by: string | null
  created_at: string
  resolved_at: string | null
  execution_status?: 'SUCCEEDED' | 'FAILED' | 'UNKNOWN' | null
  execution_result?: string | null
  executed_at?: string | null
}

export interface AgentIdentity {
  mode: 'off' | 'warn' | 'required'
  keys: {
    keyid: string
    agent: string
    registered_at: string
    revoked_at: string | null
    revoked_reason: string | null
  }[]
  failures: {
    id: number
    at: string
    agent: string
    keyid: string
    reason: string
    refused: boolean
  }[]
  // Absent from a proxy older than the key management routes.
  agents?: string[]
  can_manage?: boolean
}
