import { useState, useEffect } from 'react'
import { useParams, Link } from 'react-router-dom'
import { ArrowLeft, CreditCard, Zap, Clock, GitPullRequest, RefreshCw, Loader2 } from 'lucide-react'
import { api } from '@/lib/api'

export function CustomerDetailPage() {
  const { id } = useParams<{ id: string }>()
  const [customer, setCustomer] = useState<any>(null)
  const [usage, setUsage] = useState<any>(null)
  const [loading, setLoading] = useState(true)
  const [actionLoading, setActionLoading] = useState<string | null>(null)
  const [message, setMessage] = useState<{ type: 'ok' | 'err'; text: string } | null>(null)

  useEffect(() => {
    if (!id) return
    setLoading(true)
    Promise.all([
      api('/api/admin/billing/subscriptions').then(d => {
        const c = (d.subscriptions || []).find((s: any) => s.tenant_id === id)
        setCustomer(c || null)
      }),
      api(`/api/admin/billing/usage/${id}`).then(setUsage).catch(() => setUsage(null)),
    ]).finally(() => setLoading(false))
  }, [id])

  async function changePlan(plan: string) {
    setActionLoading('plan')
    setMessage(null)
    try {
      await api(`/api/admin/billing/set-plan/${id}`, { method: 'POST', body: { plan } })
      setMessage({ type: 'ok', text: `Plan changed to ${plan}` })
      // Reload
      const d = await api('/api/admin/billing/subscriptions')
      const c = (d.subscriptions || []).find((s: any) => s.tenant_id === id)
      setCustomer(c || null)
    } catch (e: any) {
      setMessage({ type: 'err', text: e.message })
    } finally {
      setActionLoading(null)
    }
  }

  async function cancelSubscription() {
    if (!confirm('Cancel this subscription? They will be downgraded to pay-per-fix.')) return
    setActionLoading('cancel')
    setMessage(null)
    try {
      await api(`/api/admin/billing/cancel/${id}`, { method: 'POST' })
      setMessage({ type: 'ok', text: 'Subscription canceled' })
      const d = await api('/api/admin/billing/subscriptions')
      const c = (d.subscriptions || []).find((s: any) => s.tenant_id === id)
      setCustomer(c || null)
    } catch (e: any) {
      setMessage({ type: 'err', text: e.message })
    } finally {
      setActionLoading(null)
    }
  }

  if (loading) {
    return (
      <div className="flex items-center justify-center min-h-[60vh]">
        <div className="w-8 h-8 border-4 border-orange-500 border-t-transparent rounded-full animate-spin" />
      </div>
    )
  }

  if (!customer) {
    return (
      <div className="space-y-4">
        <Link to="/customers" className="flex items-center gap-2 text-sm text-gray-400 hover:text-gray-200">
          <ArrowLeft className="w-4 h-4" /> Back to Customers
        </Link>
        <p className="text-gray-500">Customer not found: {id}</p>
      </div>
    )
  }

  return (
    <div className="space-y-6">
      <Link to="/customers" className="flex items-center gap-2 text-sm text-gray-400 hover:text-gray-200">
        <ArrowLeft className="w-4 h-4" /> Back to Customers
      </Link>

      {/* Header */}
      <div className="bg-gray-900 border border-gray-800 rounded-xl p-6">
        <div className="flex items-center justify-between">
          <div>
            <h1 className="text-xl font-bold text-white">{customer.tenant_name}</h1>
            <p className="text-xs text-gray-500 font-mono mt-1">{customer.tenant_id}</p>
          </div>
          <div className="flex items-center gap-3">
            <span className={`px-3 py-1 rounded-full text-xs font-medium ${
              customer.status === 'active' ? 'bg-emerald-500/10 text-emerald-400' :
              customer.status === 'canceled' ? 'bg-red-500/10 text-red-400' :
              'bg-amber-500/10 text-amber-400'
            }`}>
              {customer.status}
            </span>
            <span className="px-3 py-1 rounded-full text-xs font-medium bg-gray-800 text-gray-300">
              {customer.plan}
            </span>
          </div>
        </div>
      </div>

      {message && (
        <div className={`px-4 py-3 rounded-lg text-sm ${
          message.type === 'ok' ? 'bg-emerald-500/10 text-emerald-400 border border-emerald-500/20' :
          'bg-red-500/10 text-red-400 border border-red-500/20'
        }`}>
          {message.text}
        </div>
      )}

      <div className="grid grid-cols-2 gap-4">
        {/* Usage Stats */}
        <div className="bg-gray-900 border border-gray-800 rounded-xl p-5">
          <h3 className="text-sm font-semibold text-white mb-4">Usage (90 days)</h3>
          {usage ? (
            <div className="grid grid-cols-2 gap-4">
              {[
                { label: 'Fixes Used', value: customer.fixes_used, icon: Zap },
                { label: 'Total Sessions', value: usage.total_sessions || 0, icon: GitPullRequest },
                { label: 'Tokens Used', value: `${((usage.total_tokens || 0) / 1000).toFixed(0)}K`, icon: Clock },
                { label: 'AI Cost', value: `$${(usage.total_cost || 0).toFixed(2)}`, icon: CreditCard },
              ].map(s => (
                <div key={s.label} className="bg-gray-800/50 rounded-lg p-3">
                  <div className="flex items-center gap-2 mb-1">
                    <s.icon className="w-3.5 h-3.5 text-gray-500" />
                    <span className="text-xs text-gray-500">{s.label}</span>
                  </div>
                  <div className="text-lg font-bold text-white">{s.value}</div>
                </div>
              ))}
            </div>
          ) : (
            <p className="text-sm text-gray-500">No usage data available</p>
          )}
        </div>

        {/* Plan Management */}
        <div className="bg-gray-900 border border-gray-800 rounded-xl p-5">
          <h3 className="text-sm font-semibold text-white mb-4">Plan Management</h3>
          <div className="space-y-3">
            <div className="flex items-center justify-between text-sm">
              <span className="text-gray-400">Current Plan</span>
              <span className="text-white font-medium">{customer.plan}</span>
            </div>
            <div className="flex items-center justify-between text-sm">
              <span className="text-gray-400">Fixes</span>
              <span className="text-white">{customer.fixes_used}/{customer.fixes_included === -1 ? '\u221e' : customer.fixes_included}</span>
            </div>
            <div className="flex items-center justify-between text-sm">
              <span className="text-gray-400">Stripe</span>
              <span className="text-gray-500 text-xs">{customer.stripe_customer_id || 'Not linked'}</span>
            </div>
            <div className="flex items-center justify-between text-sm">
              <span className="text-gray-400">Renews</span>
              <span className="text-gray-500 text-xs">
                {customer.period_end ? new Date(customer.period_end).toLocaleDateString() : '\u2014'}
              </span>
            </div>

            <div className="border-t border-gray-800 pt-3 space-y-2">
              <div className="flex gap-2">
                {['free', 'pro', 'team', 'enterprise'].map(plan => (
                  <button
                    key={plan}
                    disabled={actionLoading === 'plan' || customer.plan === plan}
                    onClick={() => changePlan(plan)}
                    className={`px-3 py-1.5 rounded-lg text-xs font-medium transition-colors ${
                      customer.plan === plan
                        ? 'bg-orange-500/20 text-orange-400 cursor-default'
                        : 'bg-gray-800 text-gray-400 hover:bg-gray-700 hover:text-white'
                    } disabled:opacity-40`}
                  >
                    {actionLoading === 'plan' ? <Loader2 className="w-3 h-3 animate-spin" /> : plan}
                  </button>
                ))}
              </div>
              {customer.status !== 'canceled' && customer.plan !== 'free' && (
                <button
                  onClick={cancelSubscription}
                  disabled={actionLoading === 'cancel'}
                  className="w-full px-3 py-1.5 rounded-lg text-xs font-medium bg-red-500/10 text-red-400 hover:bg-red-500/20 disabled:opacity-40"
                >
                  {actionLoading === 'cancel' ? 'Canceling...' : 'Cancel Subscription'}
                </button>
              )}
            </div>
          </div>
        </div>
      </div>
    </div>
  )
}
