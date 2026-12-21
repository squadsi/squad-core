import { useState, useEffect } from 'react'
import { CreditCard, RefreshCw, Search, DollarSign, CheckCircle, XCircle, AlertCircle } from 'lucide-react'
import { api } from '@/lib/api'

interface Subscription {
  tenant_id: string
  tenant_name: string
  plan: string
  status: string
  fixes_used: number
  fixes_included: number
  stripe_customer_id: string | null
  stripe_subscription_id?: string | null
  monthly_revenue?: number
  period_end: string | null
  updated_at: string | null
}

export function SubscriptionsPage() {
  const [subscriptions, setSubscriptions] = useState<Subscription[]>([])
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')
  const [search, setSearch] = useState('')
  const [filterPlan, setFilterPlan] = useState('all')

  function load() {
    setLoading(true)
    setError('')
    api('/api/admin/billing/subscriptions')
      .then(d => setSubscriptions(d.subscriptions || []))
      .catch(() => setError('Failed to load subscriptions'))
      .finally(() => setLoading(false))
  }

  useEffect(load, [])

  const plans = [...new Set(subscriptions.map(s => s.plan))].sort()
  const filtered = subscriptions.filter(s => {
    const matchesSearch = !search ||
      s.tenant_name.toLowerCase().includes(search.toLowerCase()) ||
      s.tenant_id.toLowerCase().includes(search.toLowerCase())
    const matchesPlan = filterPlan === 'all' || s.plan === filterPlan
    return matchesSearch && matchesPlan
  })

  const totalRevenue = subscriptions.reduce((sum, s) => sum + (s.monthly_revenue || 0), 0)
  const activeCount = subscriptions.filter(s => s.status === 'active').length

  const StatusIcon = ({ status }: { status: string }) => {
    if (status === 'active') return <CheckCircle className="w-4 h-4 text-emerald-400" />
    if (status === 'canceled') return <XCircle className="w-4 h-4 text-red-400" />
    return <AlertCircle className="w-4 h-4 text-amber-400" />
  }

  if (loading) {
    return (
      <div className="flex items-center justify-center min-h-[60vh]">
        <div className="w-8 h-8 border-4 border-orange-500 border-t-transparent rounded-full animate-spin" />
      </div>
    )
  }

  if (error && subscriptions.length === 0) {
    return (
      <div className="flex flex-col items-center justify-center min-h-[60vh] gap-4">
        <p className="text-red-400 text-sm">{error}</p>
        <button onClick={load} className="flex items-center gap-2 px-3 py-2 text-sm text-gray-400 border border-gray-700 rounded-lg hover:bg-gray-800">
          <RefreshCw className="w-4 h-4" /> Retry
        </button>
      </div>
    )
  }

  return (
    <div className="space-y-6">
      <div className="flex items-center justify-between">
        <div>
          <h1 className="text-2xl font-bold text-white flex items-center gap-2">
            <CreditCard className="w-6 h-6 text-amber-400" />
            Subscriptions
          </h1>
          <p className="text-gray-500 text-sm mt-1">{subscriptions.length} total subscriptions</p>
        </div>
        <button onClick={load} className="flex items-center gap-2 px-3 py-2 text-sm text-gray-400 border border-gray-700 rounded-lg hover:bg-gray-800">
          <RefreshCw className="w-4 h-4" /> Refresh
        </button>
      </div>

      {/* Summary Cards */}
      <div className="grid grid-cols-3 gap-4">
        <div className="bg-gray-900 border border-gray-800 rounded-xl p-5">
          <div className="flex items-center mb-3">
            <div className="w-10 h-10 bg-amber-500/10 rounded-lg flex items-center justify-center">
              <DollarSign className="w-5 h-5 text-amber-400" />
            </div>
          </div>
          <div className="text-2xl font-bold text-white">${totalRevenue.toLocaleString()}</div>
          <div className="text-xs text-gray-500 mt-1">Monthly Revenue</div>
        </div>
        <div className="bg-gray-900 border border-gray-800 rounded-xl p-5">
          <div className="flex items-center mb-3">
            <div className="w-10 h-10 bg-emerald-500/10 rounded-lg flex items-center justify-center">
              <CheckCircle className="w-5 h-5 text-emerald-400" />
            </div>
          </div>
          <div className="text-2xl font-bold text-white">{activeCount}</div>
          <div className="text-xs text-gray-500 mt-1">Active Subscriptions</div>
        </div>
        <div className="bg-gray-900 border border-gray-800 rounded-xl p-5">
          <div className="flex items-center mb-3">
            <div className="w-10 h-10 bg-blue-500/10 rounded-lg flex items-center justify-center">
              <CreditCard className="w-5 h-5 text-blue-400" />
            </div>
          </div>
          <div className="text-2xl font-bold text-white">{plans.length}</div>
          <div className="text-xs text-gray-500 mt-1">Plan Types</div>
        </div>
      </div>

      {/* Filters */}
      <div className="flex gap-3">
        <div className="relative flex-1">
          <Search className="absolute left-3 top-1/2 -translate-y-1/2 w-4 h-4 text-gray-500" />
          <input
            type="text"
            placeholder="Search by name or tenant ID..."
            value={search}
            onChange={e => setSearch(e.target.value)}
            className="w-full pl-10 pr-4 py-2.5 bg-gray-900 border border-gray-800 rounded-lg text-sm text-gray-200 placeholder-gray-600 focus:outline-none focus:ring-2 focus:ring-orange-500/30 focus:border-orange-500/50"
          />
        </div>
        <select
          value={filterPlan}
          onChange={e => setFilterPlan(e.target.value)}
          className="px-4 py-2.5 bg-gray-900 border border-gray-800 rounded-lg text-sm text-gray-300 focus:outline-none focus:ring-2 focus:ring-orange-500/30"
        >
          <option value="all">All Plans</option>
          {plans.map(p => <option key={p} value={p}>{p}</option>)}
        </select>
      </div>

      {/* Table */}
      <div className="bg-gray-900 border border-gray-800 rounded-xl overflow-hidden">
        <table className="w-full text-sm">
          <thead>
            <tr className="border-b border-gray-800 bg-gray-900/50">
              <th className="text-left px-5 py-3 text-xs font-semibold text-gray-500 uppercase tracking-wider">Tenant</th>
              <th className="text-left px-5 py-3 text-xs font-semibold text-gray-500 uppercase tracking-wider">Plan</th>
              <th className="text-left px-5 py-3 text-xs font-semibold text-gray-500 uppercase tracking-wider">Status</th>
              <th className="text-left px-5 py-3 text-xs font-semibold text-gray-500 uppercase tracking-wider">Fixes</th>
              <th className="text-left px-5 py-3 text-xs font-semibold text-gray-500 uppercase tracking-wider">Stripe</th>
              <th className="text-left px-5 py-3 text-xs font-semibold text-gray-500 uppercase tracking-wider">Revenue</th>
              <th className="text-left px-5 py-3 text-xs font-semibold text-gray-500 uppercase tracking-wider">Renews</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-gray-800/50">
            {filtered.map(s => (
              <tr key={s.tenant_id} className="hover:bg-gray-800/30 transition-colors">
                <td className="px-5 py-4">
                  <div className="font-medium text-gray-200">{s.tenant_name}</div>
                  <div className="text-xs text-gray-600 font-mono">{s.tenant_id.slice(0, 20)}</div>
                </td>
                <td className="px-5 py-4">
                  <span className="px-2.5 py-1 rounded-full text-xs font-medium bg-gray-800 text-gray-300">{s.plan}</span>
                </td>
                <td className="px-5 py-4">
                  <div className="flex items-center gap-1.5">
                    <StatusIcon status={s.status} />
                    <span className="text-xs text-gray-400">{s.status}</span>
                  </div>
                </td>
                <td className="px-5 py-4">
                  <span className="text-gray-300">{s.fixes_used}</span>
                  <span className="text-gray-600">/{s.fixes_included === -1 ? '\u221e' : s.fixes_included}</span>
                </td>
                <td className="px-5 py-4">
                  <span className="text-xs text-gray-500 font-mono">
                    {s.stripe_customer_id ? s.stripe_customer_id.slice(0, 18) : '\u2014'}
                  </span>
                </td>
                <td className="px-5 py-4">
                  <span className="text-gray-300 font-medium">
                    {s.monthly_revenue !== undefined ? `$${s.monthly_revenue}` : '\u2014'}
                  </span>
                </td>
                <td className="px-5 py-4 text-gray-500 text-xs">
                  {s.period_end ? new Date(s.period_end).toLocaleDateString('en-US', { month: 'short', day: 'numeric' }) : '\u2014'}
                </td>
              </tr>
            ))}
            {filtered.length === 0 && (
              <tr>
                <td colSpan={7} className="px-5 py-12 text-center text-gray-500 text-sm">
                  {search ? 'No subscriptions match your search' : 'No subscriptions yet'}
                </td>
              </tr>
            )}
          </tbody>
        </table>
      </div>
    </div>
  )
}
