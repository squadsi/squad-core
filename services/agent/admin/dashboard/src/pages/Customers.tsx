import { useState, useEffect } from 'react'
import { Users, CheckCircle, AlertCircle, XCircle, RefreshCw } from 'lucide-react'

interface CustomerRow {
  tenant_id: string
  tenant_name: string
  plan: string
  fixes_used: number
  fixes_included: number
  fixes_remaining: number
  overage_price_usd: number
  is_retainer: boolean
  status: string
  stripe_customer_id: string | null
  period_end: string | null
  updated_at: string | null
}

interface Plan {
  key: string
  name: string
}

async function fetchCustomers(): Promise<{ subscriptions: CustomerRow[]; plans: Plan[] }> {
  const res = await fetch('/api/admin/billing/subscriptions')
  if (!res.ok) throw new Error('Failed to load customers')
  return res.json()
}

async function setPlan(tenant_id: string, plan: string): Promise<void> {
  const res = await fetch(`/api/admin/billing/set-plan/${tenant_id}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ plan }),
  })
  if (!res.ok) {
    const err = await res.json().catch(() => ({ detail: 'Failed' }))
    throw new Error(err.detail || 'Failed to set plan')
  }
}

async function cancelSub(tenant_id: string): Promise<void> {
  const res = await fetch(`/api/admin/billing/cancel/${tenant_id}`, { method: 'POST' })
  if (!res.ok) {
    const err = await res.json().catch(() => ({ detail: 'Failed' }))
    throw new Error(err.detail || 'Failed to cancel')
  }
}

function StatusBadge({ status }: { status: string }) {
  if (status === 'active')   return <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-xs font-medium bg-green-100 text-green-700"><CheckCircle className="w-3 h-3" />active</span>
  if (status === 'past_due') return <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-xs font-medium bg-amber-100 text-amber-700"><AlertCircle className="w-3 h-3" />past_due</span>
  if (status === 'canceled') return <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-xs font-medium bg-red-100 text-red-700"><XCircle className="w-3 h-3" />canceled</span>
  return <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-xs font-medium bg-gray-100 text-gray-600">{status}</span>
}

function FixesBar({ used, included }: { used: number; included: number }) {
  if (included <= 0) return <span className="text-xs text-gray-400">pay-per-fix</span>
  if (included === -1) return <span className="text-xs text-gray-400">unlimited</span>
  const pct = Math.min(100, Math.round((used / included) * 100))
  const color = pct >= 90 ? 'bg-red-500' : pct >= 70 ? 'bg-amber-500' : 'bg-emerald-500'
  return (
    <div className="flex items-center gap-2">
      <div className="w-20 bg-gray-100 rounded-full h-1.5">
        <div className={`${color} h-1.5 rounded-full`} style={{ width: `${pct}%` }} />
      </div>
      <span className="text-xs text-gray-500">{used}/{included}</span>
    </div>
  )
}

export function CustomersPage() {
  const [customers, setCustomers] = useState<CustomerRow[]>([])
  const [plans, setPlans] = useState<Plan[]>([])
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [actionLoading, setActionLoading] = useState<string | null>(null)
  const [actionError, setActionError] = useState<string | null>(null)
  const [planSelects, setPlanSelects] = useState<Record<string, string>>({})

  function load() {
    setLoading(true)
    setError(null)
    fetchCustomers()
      .then(data => {
        setCustomers(data.subscriptions)
        setPlans(data.plans)
        const defaults: Record<string, string> = {}
        data.subscriptions.forEach(c => { defaults[c.tenant_id] = c.plan })
        setPlanSelects(defaults)
      })
      .catch(e => setError(e.message))
      .finally(() => setLoading(false))
  }

  useEffect(load, [])

  async function handleSetPlan(tenant_id: string) {
    const plan = planSelects[tenant_id]
    setActionLoading(tenant_id + ':plan')
    setActionError(null)
    try {
      await setPlan(tenant_id, plan)
      load()
    } catch (e: any) {
      setActionError(e.message)
    } finally {
      setActionLoading(null)
    }
  }

  async function handleCancel(tenant_id: string, name: string) {
    if (!confirm(`Cancel subscription for "${name}"? They will be downgraded to pay-per-fix immediately.`)) return
    setActionLoading(tenant_id + ':cancel')
    setActionError(null)
    try {
      await cancelSub(tenant_id)
      load()
    } catch (e: any) {
      setActionError(e.message)
    } finally {
      setActionLoading(null)
    }
  }

  if (loading) return <div className="p-8 text-gray-500 text-sm">Loading customers…</div>

  if (error) return (
    <div className="p-8">
      <div className="flex items-center gap-2 text-red-600"><AlertCircle className="w-5 h-5" /><span>{error}</span></div>
    </div>
  )

  return (
    <div className="p-8 max-w-7xl space-y-6">
      <div className="flex items-center justify-between">
        <div>
          <h1 className="text-2xl font-bold text-gray-900 flex items-center gap-2">
            <Users className="w-6 h-6 text-blue-600" />
            Customers
          </h1>
          <p className="text-gray-500 text-sm mt-1">{customers.length} tenants — manage plans and subscriptions</p>
        </div>
        <button onClick={load} className="flex items-center gap-2 px-3 py-2 text-sm text-gray-600 border border-gray-200 rounded-lg hover:bg-gray-50">
          <RefreshCw className="w-4 h-4" /> Refresh
        </button>
      </div>

      {actionError && (
        <div className="flex items-center gap-2 text-red-600 text-sm bg-red-50 border border-red-200 rounded-lg px-4 py-3">
          <AlertCircle className="w-4 h-4 flex-shrink-0" />{actionError}
        </div>
      )}

      <div className="bg-white border border-gray-200 rounded-xl overflow-hidden">
        <table className="w-full text-sm">
          <thead>
            <tr className="border-b border-gray-100 bg-gray-50">
              <th className="text-left px-4 py-3 text-xs font-semibold text-gray-500 uppercase tracking-wider">Tenant</th>
              <th className="text-left px-4 py-3 text-xs font-semibold text-gray-500 uppercase tracking-wider">Status</th>
              <th className="text-left px-4 py-3 text-xs font-semibold text-gray-500 uppercase tracking-wider">Current Plan</th>
              <th className="text-left px-4 py-3 text-xs font-semibold text-gray-500 uppercase tracking-wider">Fixes Used</th>
              <th className="text-left px-4 py-3 text-xs font-semibold text-gray-500 uppercase tracking-wider">Renews</th>
              <th className="text-left px-4 py-3 text-xs font-semibold text-gray-500 uppercase tracking-wider">Stripe</th>
              <th className="text-left px-4 py-3 text-xs font-semibold text-gray-500 uppercase tracking-wider">Actions</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-gray-100">
            {customers.map(c => (
              <tr key={c.tenant_id} className="hover:bg-gray-50 transition-colors">
                <td className="px-4 py-3">
                  <div className="font-medium text-gray-900">{c.tenant_name}</div>
                  <div className="text-xs text-gray-400 font-mono">{c.tenant_id}</div>
                </td>
                <td className="px-4 py-3">
                  <StatusBadge status={c.status} />
                </td>
                <td className="px-4 py-3 text-gray-700 font-medium">{c.plan}</td>
                <td className="px-4 py-3">
                  <FixesBar used={c.fixes_used} included={c.fixes_included} />
                </td>
                <td className="px-4 py-3 text-gray-500 text-xs">
                  {c.period_end ? new Date(c.period_end).toLocaleDateString('en-US', { month: 'short', day: 'numeric', year: 'numeric' }) : '—'}
                </td>
                <td className="px-4 py-3 text-xs">
                  {c.stripe_customer_id
                    ? <span className="text-emerald-600 font-medium">✔ saved</span>
                    : <span className="text-gray-400">—</span>}
                </td>
                <td className="px-4 py-3">
                  <div className="flex items-center gap-2">
                    <select
                      value={planSelects[c.tenant_id] || c.plan}
                      onChange={e => setPlanSelects(p => ({ ...p, [c.tenant_id]: e.target.value }))}
                      className="text-xs border border-gray-200 rounded-lg px-2 py-1.5 bg-white text-gray-700 focus:outline-none focus:ring-2 focus:ring-blue-500"
                    >
                      {plans.map(p => <option key={p.key} value={p.key}>{p.name}</option>)}
                    </select>
                    <button
                      onClick={() => handleSetPlan(c.tenant_id)}
                      disabled={actionLoading === c.tenant_id + ':plan' || planSelects[c.tenant_id] === c.plan}
                      className="px-3 py-1.5 text-xs bg-blue-600 text-white rounded-lg hover:bg-blue-700 disabled:opacity-40 transition-colors"
                    >
                      {actionLoading === c.tenant_id + ':plan' ? '…' : 'Apply'}
                    </button>
                    {c.plan !== 'pay_per_fix' && c.status !== 'canceled' && (
                      <button
                        onClick={() => handleCancel(c.tenant_id, c.tenant_name)}
                        disabled={actionLoading === c.tenant_id + ':cancel'}
                        className="px-3 py-1.5 text-xs border border-red-200 text-red-600 rounded-lg hover:bg-red-50 disabled:opacity-40 transition-colors"
                      >
                        {actionLoading === c.tenant_id + ':cancel' ? '…' : 'Cancel'}
                      </button>
                    )}
                  </div>
                </td>
              </tr>
            ))}
            {customers.length === 0 && (
              <tr><td colSpan={7} className="px-4 py-8 text-center text-gray-400 text-sm">No customers yet</td></tr>
            )}
          </tbody>
        </table>
      </div>
    </div>
  )
}
