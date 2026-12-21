import { useState, useEffect } from 'react'
import { CreditCard, Zap, CheckCircle, AlertCircle, GitPullRequest, TrendingUp } from 'lucide-react'

interface Plan {
  key: string
  name: string
  monthly_price_usd: number
  fixes_included: number
  overage_price_usd: number
  is_retainer: boolean
}

interface Subscription {
  tenant_id: string
  plan: string
  plan_name: string
  monthly_price_usd: number
  fixes_included: number
  fixes_used: number
  fixes_remaining: number
  overage_price_usd: number
  is_retainer: boolean
  period_start: string | null
  period_end: string | null
  status: string
  stripe_customer_id: string | null
  stripe_test_mode: boolean
  available_plans: Plan[]
}

async function startSetupPayment(): Promise<string> {
  const res = await fetch('/api/billing/setup-payment', { method: 'POST' })
  if (!res.ok) {
    const err = await res.json().catch(() => ({ detail: 'Unknown error' }))
    throw new Error(err.detail || 'Setup failed')
  }
  return (await res.json()).setup_url
}

async function fetchSubscription(): Promise<Subscription> {
  const res = await fetch('/api/billing/subscription')
  if (!res.ok) throw new Error('Failed to load billing info')
  return res.json()
}

async function startCheckout(plan: string): Promise<string> {
  const res = await fetch('/api/billing/checkout', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ plan }),
  })
  if (!res.ok) {
    const err = await res.json().catch(() => ({ detail: 'Unknown error' }))
    throw new Error(err.detail || 'Checkout failed')
  }
  return (await res.json()).checkout_url
}

function FixesBar({ used, included }: { used: number; included: number }) {
  if (included <= 0) return null
  const pct = Math.min(100, Math.round((used / included) * 100))
  const color = pct >= 90 ? 'bg-red-500' : pct >= 70 ? 'bg-amber-500' : 'bg-emerald-500'
  return (
    <div>
      <div className="flex justify-between text-sm text-gray-600 mb-1">
        <span>{used} fixes used</span>
        <span>{included} included</span>
      </div>
      <div className="w-full bg-gray-100 rounded-full h-2.5">
        <div className={`${color} h-2.5 rounded-full transition-all duration-500`} style={{ width: `${pct}%` }} />
      </div>
      <p className="text-xs text-gray-400 mt-1">{pct}% of monthly fixes used</p>
    </div>
  )
}

function PlanCard({
  plan,
  isCurrent,
  onUpgrade,
  loading,
}: {
  plan: Plan
  isCurrent: boolean
  onUpgrade: (key: string) => void
  loading: boolean
}) {
  const isEnterprise = plan.key === 'enterprise'
  const isPayPerFix = plan.key === 'pay_per_fix'

  return (
    <div className={`border rounded-xl p-5 flex flex-col gap-3 transition-all ${
      isCurrent ? 'border-blue-500 bg-blue-50 shadow-sm' : 'border-gray-200 bg-white hover:border-gray-300'
    }`}>
      <div>
        <h3 className="font-semibold text-gray-900">{plan.name}</h3>
        <p className="text-xs text-gray-500 mt-0.5">
          {isPayPerFix
            ? 'No monthly fee'
            : plan.fixes_included === -1
            ? 'Unlimited fixes'
            : `${plan.fixes_included} fixes/mo included`}
        </p>
      </div>

      <div>
        {plan.monthly_price_usd > 0 ? (
          <div>
            <span className="text-2xl font-bold text-gray-900">${plan.monthly_price_usd}</span>
            <span className="text-sm text-gray-500">/mo</span>
          </div>
        ) : isEnterprise ? (
          <span className="text-lg font-bold text-gray-900">Custom</span>
        ) : (
          <span className="text-2xl font-bold text-gray-900">$0<span className="text-sm font-normal text-gray-500">/mo</span></span>
        )}
        {plan.overage_price_usd > 0 && (
          <p className="text-xs text-gray-400 mt-0.5">
            ${plan.overage_price_usd}/fix {isPayPerFix ? '' : 'over quota'}
          </p>
        )}
      </div>

      {isCurrent ? (
        <div className="flex items-center gap-2 text-blue-600 text-sm font-medium">
          <CheckCircle className="w-4 h-4" />
          Current plan
        </div>
      ) : isEnterprise ? (
        <a
          href="mailto:hello@squad.example.com?subject=Enterprise Plan"
          className="w-full py-2 px-4 rounded-lg text-sm bg-gray-900 text-white text-center hover:bg-gray-700 transition-colors"
        >
          Contact us
        </a>
      ) : isPayPerFix ? (
        <button
          onClick={() => onUpgrade(plan.key)}
          disabled={loading}
          className="w-full py-2 px-4 rounded-lg text-sm border border-gray-300 text-gray-700 hover:bg-gray-50 transition-colors disabled:opacity-50"
        >
          Switch to Pay Per Fix
        </button>
      ) : (
        <button
          onClick={() => onUpgrade(plan.key)}
          disabled={loading}
          className="w-full py-2 px-4 rounded-lg text-sm bg-blue-600 text-white hover:bg-blue-700 transition-colors disabled:opacity-50"
        >
          {loading ? 'Redirecting…' : 'Upgrade'}
        </button>
      )}
    </div>
  )
}

export function BillingPage() {
  const [sub, setSub] = useState<Subscription | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [checkoutLoading, setCheckoutLoading] = useState<string | null>(null)
  const [setupLoading, setSetupLoading] = useState(false)

  useEffect(() => {
    fetchSubscription()
      .then(setSub)
      .catch(e => setError(e.message))
      .finally(() => setLoading(false))

    const params = new URLSearchParams(window.location.search)
    if (params.get('upgraded') === '1') {
      window.history.replaceState({}, '', window.location.pathname)
    }
  }, [])

  async function handleSetupPayment() {
    setSetupLoading(true)
    try {
      const url = await startSetupPayment()
      window.location.href = url
    } catch (e: any) {
      setError(e.message)
      setSetupLoading(false)
    }
  }

  async function handleUpgrade(planKey: string) {
    setCheckoutLoading(planKey)
    try {
      const url = await startCheckout(planKey)
      window.location.href = url
    } catch (e: any) {
      setError(e.message)
      setCheckoutLoading(null)
    }
  }

  if (loading) return <div className="p-8 text-gray-500 text-sm">Loading billing info…</div>

  if (error) return (
    <div className="p-8">
      <div className="flex items-center gap-2 text-red-600">
        <AlertCircle className="w-5 h-5" /><span>{error}</span>
      </div>
    </div>
  )

  if (!sub) return null

  const renewalDate = sub.period_end
    ? new Date(sub.period_end).toLocaleDateString('en-US', { month: 'long', day: 'numeric', year: 'numeric' })
    : null

  const isPayPerFix = sub.plan === 'pay_per_fix'
  const isUnlimited = sub.fixes_included === -1

  return (
    <div className="p-8 max-w-4xl space-y-8">
      {/* Header */}
      <div className="flex items-start justify-between">
        <div>
          <h1 className="text-2xl font-bold text-gray-900 flex items-center gap-2">
            <CreditCard className="w-6 h-6 text-blue-600" />
            Billing
          </h1>
          <p className="text-gray-500 text-sm mt-1">
            You're charged per PR opened — no PR, no charge.
          </p>
        </div>
        {sub.stripe_test_mode && (
          <span className="px-3 py-1 bg-amber-100 text-amber-700 text-xs font-bold rounded-full border border-amber-300 uppercase tracking-wide">
            Test Mode — no real charges
          </span>
        )}
      </div>

      {/* Current plan summary */}
      <div className="bg-white border border-gray-200 rounded-xl p-6 space-y-5">
        <div className="flex items-center justify-between">
          <div>
            <h2 className="text-lg font-semibold text-gray-900">{sub.plan_name}</h2>
            {sub.is_retainer && renewalDate && (
              <p className="text-sm text-gray-500">Renews {renewalDate}</p>
            )}
            {isPayPerFix && (
              <p className="text-sm text-gray-500">${sub.overage_price_usd} per PR opened</p>
            )}
          </div>
          <div className={`px-3 py-1 rounded-full text-xs font-medium ${
            sub.status === 'active' ? 'bg-green-100 text-green-700' :
            sub.status === 'past_due' ? 'bg-amber-100 text-amber-700' :
            'bg-red-100 text-red-700'
          }`}>
            {sub.status}
          </div>
        </div>

        {/* Usage bar — only for retainer plans */}
        {sub.is_retainer && !isUnlimited && (
          <FixesBar used={sub.fixes_used} included={sub.fixes_included} />
        )}

        {/* Stats */}
        <div className="grid grid-cols-3 gap-4 pt-2 border-t border-gray-100">
          <div className="text-center">
            <div className="flex items-center justify-center gap-1 text-2xl font-bold text-gray-900">
              <GitPullRequest className="w-5 h-5 text-blue-500" />
              {sub.fixes_used}
            </div>
            <p className="text-xs text-gray-500">PRs opened this month</p>
          </div>
          <div className="text-center">
            <p className="text-2xl font-bold text-gray-900">
              {isUnlimited ? '∞' : isPayPerFix ? '—' : sub.fixes_remaining}
            </p>
            <p className="text-xs text-gray-500">
              {isPayPerFix ? 'Pay per fix' : 'Fixes remaining'}
            </p>
          </div>
          <div className="text-center">
            <p className="text-2xl font-bold text-gray-900">
              ${sub.overage_price_usd > 0 ? sub.overage_price_usd : '0'}
            </p>
            <p className="text-xs text-gray-500">
              {isPayPerFix ? 'Per PR' : isUnlimited ? 'No overage' : 'Per fix over quota'}
            </p>
          </div>
        </div>

        {/* Pay-per-fix: no card saved yet */}
        {isPayPerFix && !sub.stripe_customer_id && (
          <div className="flex items-start justify-between gap-4 bg-blue-50 border border-blue-200 rounded-lg p-4">
            <div className="flex items-start gap-2">
              <Zap className="w-4 h-4 text-blue-500 mt-0.5 flex-shrink-0" />
              <div>
                <p className="text-sm font-medium text-blue-800">Add a payment method</p>
                <p className="text-xs text-blue-600 mt-0.5">
                  Save a card to enable automatic $20 charges per PR opened.
                </p>
              </div>
            </div>
            <button
              onClick={handleSetupPayment}
              disabled={setupLoading}
              className="flex-shrink-0 px-4 py-2 bg-blue-600 text-white text-sm rounded-lg hover:bg-blue-700 transition-colors disabled:opacity-50"
            >
              {setupLoading ? 'Redirecting…' : 'Add card'}
            </button>
          </div>
        )}

        {/* Pay-per-fix: card saved */}
        {isPayPerFix && sub.stripe_customer_id && (
          <div className="flex items-center gap-2 text-emerald-600 text-sm">
            <CheckCircle className="w-4 h-4" />
            Payment method saved — you'll be charged $20 per PR opened.
          </div>
        )}

        {/* Over quota warning */}
        {sub.is_retainer && !isUnlimited && sub.fixes_remaining === 0 && (
          <div className="flex items-start gap-2 bg-amber-50 border border-amber-200 rounded-lg p-3">
            <AlertCircle className="w-4 h-4 text-amber-500 mt-0.5 flex-shrink-0" />
            <p className="text-sm text-amber-700">
              Monthly fixes exhausted. Additional PRs are charged at ${sub.overage_price_usd} each.
            </p>
          </div>
        )}
      </div>

      {/* Plans */}
      <div>
        <h2 className="text-base font-semibold text-gray-900 mb-1 flex items-center gap-2">
          <TrendingUp className="w-4 h-4 text-blue-500" />
          Plans
        </h2>
        <p className="text-xs text-gray-400 mb-4">
          Retainer plans include fixes at a lower per-fix rate. Overage charged automatically.
        </p>
        <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-4">
          {sub.available_plans.map(plan => (
            <PlanCard
              key={plan.key}
              plan={plan}
              isCurrent={plan.key === sub.plan}
              onUpgrade={handleUpgrade}
              loading={checkoutLoading === plan.key}
            />
          ))}
        </div>
      </div>

      <p className="text-xs text-gray-400">
        Payments processed by Stripe. Retainer renews monthly. Cancel anytime — stays active until period ends.
      </p>
    </div>
  )
}
