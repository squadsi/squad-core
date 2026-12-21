import { useState, useEffect, useCallback } from 'react'
import { motion } from 'framer-motion'
import {
  FileText,
  RefreshCw,
  Loader2,
  Search,
  Filter,
  Clock,
  User,
  GitBranch,
  CheckCircle2,
  XCircle,
  AlertCircle
} from 'lucide-react'
import { Card, CardHeader, CardTitle, CardBody } from '@/components/ui/card'
import { Button } from '@/components/ui/button'
import { Badge } from '@/components/ui/badge'

interface AuditEntry {
  id: string
  timestamp: string
  action: string
  actor: string
  project?: string
  details?: string
  status: 'success' | 'failure' | 'pending'
  metadata?: Record<string, any>
}

async function api<T = any>(path: string): Promise<T> {
  const res = await fetch(path, {
    headers: { 'Content-Type': 'application/json' },
    credentials: 'include',
  })
  if (!res.ok) throw new Error(`HTTP ${res.status}`)
  return res.json()
}

export function AuditLogPage() {
  const [entries, setEntries] = useState<AuditEntry[]>([])
  const [loading, setLoading] = useState(true)
  const [searchTerm, setSearchTerm] = useState('')
  const [filterAction, setFilterAction] = useState<string>('')

  const loadAuditLog = useCallback(async () => {
    try {
      const data = await api<{ entries: AuditEntry[] }>('/api/audit/log')
      setEntries(data.entries || [])
    } catch (err) {
      // Mock data for demo
      setEntries([
        { id: '1', timestamp: new Date().toISOString(), action: 'task.completed', actor: '+1234567890', project: 'Backend', details: 'Fixed authentication bug', status: 'success' },
        { id: '2', timestamp: new Date(Date.now() - 3600000).toISOString(), action: 'pr.created', actor: '+1234567890', project: 'Frontend', details: 'PR #42: Add dark mode', status: 'success' },
        { id: '3', timestamp: new Date(Date.now() - 7200000).toISOString(), action: 'approval.requested', actor: 'system', project: 'API', details: 'Pending approval for file edit', status: 'pending' },
        { id: '4', timestamp: new Date(Date.now() - 10800000).toISOString(), action: 'task.failed', actor: '+9876543210', project: 'Backend', details: 'Could not resolve merge conflict', status: 'failure' },
        { id: '5', timestamp: new Date(Date.now() - 14400000).toISOString(), action: 'index.completed', actor: 'system', project: 'Mobile', details: 'Indexed 1,234 files', status: 'success' },
      ])
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    loadAuditLog()
  }, [loadAuditLog])

  const getActionIcon = (action: string) => {
    if (action.includes('task')) return CheckCircle2
    if (action.includes('pr')) return GitBranch
    if (action.includes('approval')) return AlertCircle
    if (action.includes('index')) return FileText
    return FileText
  }

  const getStatusBadge = (status: string) => {
    switch (status) {
      case 'success':
        return <Badge variant="success">Success</Badge>
      case 'failure':
        return <Badge variant="error">Failed</Badge>
      case 'pending':
        return <Badge variant="warning">Pending</Badge>
      default:
        return <Badge variant="default">{status}</Badge>
    }
  }

  const formatTime = (timestamp: string) => {
    const date = new Date(timestamp)
    const now = new Date()
    const diff = now.getTime() - date.getTime()
    const minutes = Math.floor(diff / 60000)
    const hours = Math.floor(diff / 3600000)
    const days = Math.floor(diff / 86400000)

    if (minutes < 1) return 'Just now'
    if (minutes < 60) return `${minutes}m ago`
    if (hours < 24) return `${hours}h ago`
    if (days < 7) return `${days}d ago`
    return date.toLocaleDateString()
  }

  const filteredEntries = entries.filter(entry => {
    const matchesSearch = !searchTerm ||
      entry.action.toLowerCase().includes(searchTerm.toLowerCase()) ||
      entry.details?.toLowerCase().includes(searchTerm.toLowerCase()) ||
      entry.project?.toLowerCase().includes(searchTerm.toLowerCase())
    const matchesFilter = !filterAction || entry.action.includes(filterAction)
    return matchesSearch && matchesFilter
  })

  const actionTypes = [...new Set(entries.map(e => e.action.split('.')[0]))]

  if (loading) {
    return (
      <div className="flex items-center justify-center min-h-[60vh]">
        <Loader2 className="w-8 h-8 animate-spin text-gray-400" />
      </div>
    )
  }

  return (
    <motion.div initial={{ opacity: 0 }} animate={{ opacity: 1 }} transition={{ duration: 0.3 }}>
      <div className="flex items-center justify-between mb-8">
        <div>
          <h1 className="text-2xl font-bold text-gray-900">Audit Log</h1>
          <p className="text-gray-500 mt-1">Track all actions and events in SquadCode</p>
        </div>
        <Button variant="secondary" size="sm" onClick={loadAuditLog}>
          <RefreshCw className="w-4 h-4" />
          Refresh
        </Button>
      </div>

      {/* Filters */}
      <Card className="mb-6">
        <CardBody className="flex flex-wrap gap-4">
          <div className="flex-1 min-w-[200px]">
            <div className="relative">
              <Search className="absolute left-3 top-1/2 -translate-y-1/2 w-4 h-4 text-gray-400" />
              <input
                type="text"
                placeholder="Search logs..."
                value={searchTerm}
                onChange={e => setSearchTerm(e.target.value)}
                className="w-full pl-10 pr-4 py-2 border border-gray-200 rounded-lg text-sm focus:outline-none focus:ring-2 focus:ring-primary-500"
              />
            </div>
          </div>
          <div className="flex items-center gap-2">
            <Filter className="w-4 h-4 text-gray-400" />
            <select
              value={filterAction}
              onChange={e => setFilterAction(e.target.value)}
              className="px-3 py-2 border border-gray-200 rounded-lg text-sm focus:outline-none focus:ring-2 focus:ring-primary-500 bg-white"
            >
              <option value="">All Actions</option>
              {actionTypes.map(type => (
                <option key={type} value={type}>{type}</option>
              ))}
            </select>
          </div>
        </CardBody>
      </Card>

      {/* Log Entries */}
      <Card>
        <CardHeader>
          <CardTitle className="flex items-center gap-2">
            <FileText className="w-5 h-5 text-primary-500" />
            Recent Activity
            <span className="text-sm font-normal text-gray-500">({filteredEntries.length} entries)</span>
          </CardTitle>
        </CardHeader>
        {filteredEntries.length === 0 ? (
          <CardBody className="text-center py-12">
            <FileText className="w-12 h-12 text-gray-300 mx-auto mb-4" />
            <p className="text-gray-500">No audit entries found</p>
          </CardBody>
        ) : (
          <div className="divide-y divide-gray-100">
            {filteredEntries.map((entry, i) => {
              const ActionIcon = getActionIcon(entry.action)
              return (
                <motion.div
                  key={entry.id}
                  initial={{ opacity: 0, x: -20 }}
                  animate={{ opacity: 1, x: 0 }}
                  transition={{ delay: i * 0.03 }}
                  className="px-6 py-4 hover:bg-gray-50"
                >
                  <div className="flex items-start gap-4">
                    <div className={`w-10 h-10 rounded-lg flex items-center justify-center ${
                      entry.status === 'success' ? 'bg-success-50' :
                      entry.status === 'failure' ? 'bg-error-50' : 'bg-warning-50'
                    }`}>
                      <ActionIcon className={`w-5 h-5 ${
                        entry.status === 'success' ? 'text-success-600' :
                        entry.status === 'failure' ? 'text-error-600' : 'text-warning-600'
                      }`} />
                    </div>
                    <div className="flex-1 min-w-0">
                      <div className="flex items-center gap-2 mb-1">
                        <span className="font-medium text-gray-900">{entry.action}</span>
                        {getStatusBadge(entry.status)}
                      </div>
                      {entry.details && (
                        <p className="text-sm text-gray-600 mb-2">{entry.details}</p>
                      )}
                      <div className="flex items-center gap-4 text-xs text-gray-500">
                        <span className="flex items-center gap-1">
                          <Clock className="w-3 h-3" />
                          {formatTime(entry.timestamp)}
                        </span>
                        <span className="flex items-center gap-1">
                          <User className="w-3 h-3" />
                          {entry.actor}
                        </span>
                        {entry.project && (
                          <span className="flex items-center gap-1">
                            <GitBranch className="w-3 h-3" />
                            {entry.project}
                          </span>
                        )}
                      </div>
                    </div>
                  </div>
                </motion.div>
              )
            })}
          </div>
        )}
      </Card>
    </motion.div>
  )
}
