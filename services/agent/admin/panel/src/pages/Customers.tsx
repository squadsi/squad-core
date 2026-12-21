import { useState, useEffect } from 'react'
import { Link } from 'react-router-dom'
import { Users, Search, ArrowUpRight, CheckCircle, XCircle, AlertCircle, RefreshCw } from 'lucide-react'
import { api } from '@/lib/api'

interface Customer {
  tenant_id: string
  tenant_name: string
  plan: string
  fixes_used: number
  fixes_included: number
  status: string
  stripe_customer_id: string | null
  period_end: string | null
  updated_at: string | null
}

export function CustomersPage() {
  const [customers, setCustomers] = useState<Customer[]>([])
  const [loading, setLoading] = useState(true)
  const [search, setSearch] = useState('')
  const [filterPlan, setFilterPlan] = useState('all')

  function load() {
    setLoading(true)
    api('/api/admin/billing/subscriptions')
      .then(d => setCustomers(d.subscriptions || []))
      .catch(() => {})
      .finally(() => setLoading(false))
  }

  useEffect(load, [])

  const filtered = customers.filter(c => {
    const matchesSearch = !search ||
      c.tenant_name.toLowerCase().includes(search.toLowerCase()) ||
      c.tenant_id.toLowerCase().includes(search.toLowerCase())
    const matchesPlan = filterPlan === 'all' || c.plan === filterPlan
    return matchesSearch && matchesPlan
  })

  const plans = [...new Set(customers.map(c => c.plan))]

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

  return (
    <div className="space-y-6">
      <div className="flex items-center justify-between">
        <div>
          <h1 className="text-2xl font-bold text-white flex items-center gap-2">
            <Users className="w-6 h-6 text-blue-400" />
            Customers
          </h1>
          <p className="text-gray-500 text-sm mt-1">{customers.length} tenants</p>
        </div>
        <button onClick={load} className="flex items-center gap-2 px-3 py-2 text-sm text-gray-400 border border-gray-700 rounded-lg hover:bg-gray-800">
          <RefreshCw className="w-4 h-4" /> Refresh
        </button>
      </div>

      {/* Filters */}
      <div className="flex gap-3">
        <div className="relative flex-1">
          <Search className="absolute left-3 top-1/2 -translate-y-1/2 w-4 h-4 text-gray-500" />
          <input
            type="text"
            placeholder="Search by name or ID..."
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
              <th className="text-left px-5 py-3 text-xs font-semibold text-gray-500 uppercase tracking-wider">Status</th>
              <th className="text-left px-5 py-3 text-xs font-semibold text-gray-500 uppercase tracking-wider">Plan</th>
              <th className="text-left px-5 py-3 text-xs font-semibold text-gray-500 uppercase tracking-wider">Usage</th>
              <th className="text-left px-5 py-3 text-xs font-semibold text-gray-500 uppercase tracking-wider">Renews</th>
              <th className="text-right px-5 py-3 text-xs font-semibold text-gray-500 uppercase tracking-wider"></th>
            </tr>
          </thead>
          <tbody className="divide-y divide-gray-800/50">
            {filtered.map(c => (
              <tr key={c.tenant_id} className="hover:bg-gray-800/30 transition-colors">
                <td className="px-5 py-4">
                  <div className="font-medium text-gray-200">{c.tenant_name}</div>
                  <div className="text-xs text-gray-600 font-mono">{c.tenant_id.slice(0, 20)}</div>
                </td>
                <td className="px-5 py-4">
                  <div className="flex items-center gap-1.5">
                    <StatusIcon status={c.status} />
                    <span className="text-xs text-gray-400">{c.status}</span>
                  </div>
                </td>
                <td className="px-5 py-4">
                  <span className="px-2.5 py-1 rounded-full text-xs font-medium bg-gray-800 text-gray-300">{c.plan}</span>
                </td>
                <td className="px-5 py-4">
                  <span className="text-gray-300">{c.fixes_used}</span>
                  <span className="text-gray-600">/{c.fixes_included === -1 ? '\u221e' : c.fixes_included}</span>
                  <span className="text-xs text-gray-600 ml-1">fixes</span>
                </td>
                <td className="px-5 py-4 text-gray-500 text-xs">
                  {c.period_end ? new Date(c.period_end).toLocaleDateString('en-US', { month: 'short', day: 'numeric' }) : '\u2014'}
                </td>
                <td className="px-5 py-4 text-right">
                  <Link
                    to={`/customers/${c.tenant_id}`}
                    className="inline-flex items-center gap-1 text-xs text-orange-400 hover:text-orange-300"
                  >
                    Manage <ArrowUpRight className="w-3 h-3" />
                  </Link>
                </td>
              </tr>
            ))}
            {filtered.length === 0 && (
              <tr>
                <td colSpan={6} className="px-5 py-12 text-center text-gray-500 text-sm">
                  {search ? 'No customers match your search' : 'No customers yet'}
                </td>
              </tr>
            )}
          </tbody>
        </table>
      </div>
    </div>
  )
}
