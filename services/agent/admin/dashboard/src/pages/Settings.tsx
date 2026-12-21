import { useState, useEffect, useCallback } from 'react'

const LOG_MODES = [
  { value: 'silent', label: 'Silent', description: 'Only final result — PR link or failure' },
  { value: 'normal', label: 'Normal', description: 'Progress updates + final result' },
  { value: 'verbose', label: 'Verbose', description: 'Progress + errors + build details' },
  { value: 'debug', label: 'Debug', description: 'Everything — full pipeline state, agent decisions' },
]

async function api<T = any>(path: string, options: { method?: string; body?: any } = {}): Promise<T> {
  const res = await fetch(path, {
    method: options.method || 'GET',
    headers: { 'Content-Type': 'application/json' },
    credentials: 'include',
    ...(options.body ? { body: JSON.stringify(options.body) } : {}),
  })
  if (!res.ok) throw new Error(`API error: ${res.status}`)
  return res.json()
}

interface TenantSettings {
  log_mode?: string
  [key: string]: any
}

export function SettingsPage() {
  const [settings, setSettings] = useState<TenantSettings>({})
  const [loading, setLoading] = useState(true)
  const [saving, setSaving] = useState(false)
  const [message, setMessage] = useState('')

  const loadSettings = useCallback(async () => {
    try {
      const data = await api<TenantSettings>('/api/settings/tenant')
      setSettings(data)
    } catch (err) {
      console.error('Failed to load settings:', err)
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => { loadSettings() }, [loadSettings])

  const updateSetting = async (key: string, value: any) => {
    setSaving(true)
    setMessage('')
    try {
      const updated = await api<TenantSettings>('/api/settings/tenant', {
        method: 'PUT',
        body: { [key]: value },
      })
      setSettings(updated)
      setMessage('Saved')
      setTimeout(() => setMessage(''), 2000)
    } catch (err) {
      setMessage('Failed to save')
    } finally {
      setSaving(false)
    }
  }

  if (loading) {
    return (
      <div className="p-8">
        <div className="animate-pulse space-y-4">
          <div className="h-8 bg-gray-200 rounded w-48"></div>
          <div className="h-32 bg-gray-200 rounded"></div>
        </div>
      </div>
    )
  }

  return (
    <div className="p-8 max-w-3xl">
      <h1 className="text-2xl font-bold text-gray-900 mb-1">Settings</h1>
      <p className="text-gray-500 mb-8">Configure workspace behavior and notifications</p>

      {message && (
        <div className={`mb-4 px-4 py-2 rounded text-sm ${
          message === 'Saved' ? 'bg-green-50 text-green-700' : 'bg-red-50 text-red-700'
        }`}>
          {message}
        </div>
      )}

      {/* Log Mode */}
      <div className="bg-white rounded-xl border border-gray-200 p-6 mb-6">
        <h2 className="text-lg font-semibold text-gray-900 mb-1">Log Mode</h2>
        <p className="text-sm text-gray-500 mb-4">
          Controls how much detail is shown during task execution
        </p>

        <div className="space-y-3">
          {LOG_MODES.map(mode => (
            <label
              key={mode.value}
              className={`flex items-start gap-3 p-3 rounded-lg border cursor-pointer transition-all ${
                settings.log_mode === mode.value || (!settings.log_mode && mode.value === 'normal')
                  ? 'border-blue-500 bg-blue-50'
                  : 'border-gray-200 hover:border-gray-300'
              }`}
            >
              <input
                type="radio"
                name="log_mode"
                value={mode.value}
                checked={settings.log_mode === mode.value || (!settings.log_mode && mode.value === 'normal')}
                onChange={() => updateSetting('log_mode', mode.value)}
                disabled={saving}
                className="mt-1"
              />
              <div>
                <div className="font-medium text-gray-900">{mode.label}</div>
                <div className="text-sm text-gray-500">{mode.description}</div>
              </div>
            </label>
          ))}
        </div>
      </div>

      {/* Notification Preferences */}
      <div className="bg-white rounded-xl border border-gray-200 p-6 mb-6">
        <h2 className="text-lg font-semibold text-gray-900 mb-1">Notifications</h2>
        <p className="text-sm text-gray-500 mb-4">
          Choose what notifications you receive during execution
        </p>

        <div className="space-y-3">
          <label className="flex items-center justify-between p-3 rounded-lg border border-gray-200">
            <div>
              <div className="font-medium text-gray-900">Progress updates</div>
              <div className="text-sm text-gray-500">Cloning, editing, building status</div>
            </div>
            <input
              type="checkbox"
              checked={settings.notify_progress !== false}
              onChange={(e) => updateSetting('notify_progress', e.target.checked)}
              disabled={saving}
              className="w-5 h-5 rounded"
            />
          </label>

          <label className="flex items-center justify-between p-3 rounded-lg border border-gray-200">
            <div>
              <div className="font-medium text-gray-900">CI status</div>
              <div className="text-sm text-gray-500">Report CI pass/fail after PR creation</div>
            </div>
            <input
              type="checkbox"
              checked={settings.notify_ci !== false}
              onChange={(e) => updateSetting('notify_ci', e.target.checked)}
              disabled={saving}
              className="w-5 h-5 rounded"
            />
          </label>

          <label className="flex items-center justify-between p-3 rounded-lg border border-gray-200">
            <div>
              <div className="font-medium text-gray-900">ROI summary</div>
              <div className="text-sm text-gray-500">Time saved report after task completion</div>
            </div>
            <input
              type="checkbox"
              checked={settings.notify_roi !== false}
              onChange={(e) => updateSetting('notify_roi', e.target.checked)}
              disabled={saving}
              className="w-5 h-5 rounded"
            />
          </label>
        </div>
      </div>

      {/* Execution Settings */}
      <div className="bg-white rounded-xl border border-gray-200 p-6">
        <h2 className="text-lg font-semibold text-gray-900 mb-1">Execution</h2>
        <p className="text-sm text-gray-500 mb-4">
          Configure how the agent executes tasks
        </p>

        <div className="space-y-4">
          <div>
            <label className="block text-sm font-medium text-gray-700 mb-1">
              Max pipeline retries
            </label>
            <select
              value={settings.max_retries || 3}
              onChange={(e) => updateSetting('max_retries', parseInt(e.target.value))}
              disabled={saving}
              className="w-full px-3 py-2 border border-gray-300 rounded-lg text-sm"
            >
              <option value={1}>1 attempt</option>
              <option value={2}>2 attempts</option>
              <option value={3}>3 attempts (default)</option>
              <option value={5}>5 attempts</option>
            </select>
          </div>

          <label className="flex items-center justify-between p-3 rounded-lg border border-gray-200">
            <div>
              <div className="font-medium text-gray-900">Auto-confirm on success</div>
              <div className="text-sm text-gray-500">Skip ✅ confirmation if CI passes</div>
            </div>
            <input
              type="checkbox"
              checked={settings.auto_confirm === true}
              onChange={(e) => updateSetting('auto_confirm', e.target.checked)}
              disabled={saving}
              className="w-5 h-5 rounded"
            />
          </label>
        </div>
      </div>
    </div>
  )
}
