import { useParams, useNavigate } from 'react-router-dom'
import { useState, useEffect } from 'react'
import { motion } from 'framer-motion'
import {
  ArrowLeft,
  Plus,
  GitBranch,
  Settings,
  Trash2,
  FileCode,
  Database,
  AlertTriangle,
  CheckCircle2,
  Loader2,
  FileText,
  Edit3,
  AlertCircle,
  Sparkles,
  RefreshCw,
  Wrench,
  X,
  Terminal
} from 'lucide-react'
import type { Workspace as WorkspaceType, Project, Repo } from '@/lib/api'
import { fetchWorkspaceHealth, fetchWorkspaceVibeFiles, updateVibeFile } from '@/lib/api'
import { Button } from '@/components/ui/button'
import { Card, CardHeader, CardTitle, CardBody } from '@/components/ui/card'
import { Badge } from '@/components/ui/badge'
import { VibeFileEditor } from '@/components/VibeFileEditor'
import { cn } from '@/lib/utils'

interface WorkspacePageProps {
  workspaces: Record<string, WorkspaceType>
  projects: Record<string, Project>
  onAddProject: (workspaceId: string) => void
  onDeleteWorkspace: (workspaceId: string) => void
}

interface VibeFile {
  name: string
  exists: boolean
  content?: string
  size?: number
}

interface ParsedIssue {
  id: string
  severity: 'critical' | 'warning' | 'info'
  title: string
  description: string
}

// Parse issue strings like "missing:CLAUDE.md" or "missing:repo_folder:proj_123/repo" into readable objects
function parseIssue(issueStr: string, index: number): ParsedIssue {
  const parts = issueStr.split(':')

  // Handle different formats:
  // "missing:CLAUDE.md" -> type=missing, subtype=null, target=CLAUDE.md
  // "missing:repo_folder:proj_123/v1" -> type=missing, subtype=repo_folder, target=proj_123/v1
  // "not_indexed:proj_123/repo" -> type=not_indexed, target=proj_123/repo

  const type = parts[0]
  let subtype = ''
  let target = ''

  if (parts.length === 2) {
    target = parts[1]
  } else if (parts.length >= 3) {
    subtype = parts[1]
    target = parts.slice(2).join(':')
  }

  // Format target for display (extract repo name from path)
  const displayTarget = target.includes('/') ? target.split('/').pop() : target

  // Issue definitions
  if (type === 'missing' && subtype === 'repo_folder') {
    return {
      id: `issue-${index}`,
      severity: 'warning',
      title: `Missing repo folder: ${displayTarget}`,
      description: `The repository folder for "${target}" was not found. Try re-indexing.`
    }
  }

  if (type === 'missing' && subtype === 'repo_claude') {
    return {
      id: `issue-${index}`,
      severity: 'info',
      title: `Missing CLAUDE.md: ${displayTarget}`,
      description: `Repository "${displayTarget}" is missing CLAUDE.md context file.`
    }
  }

  if (type === 'missing' && subtype === 'project_folder') {
    return {
      id: `issue-${index}`,
      severity: 'critical',
      title: `Missing project folder`,
      description: `Project folder for "${target}" not found.`
    }
  }

  if (type === 'missing' && subtype.startsWith('project_')) {
    const fileType = subtype.replace('project_', '').toUpperCase() + '.md'
    return {
      id: `issue-${index}`,
      severity: 'info',
      title: `Missing ${fileType}`,
      description: `Project is missing ${fileType} context file.`
    }
  }

  if (type === 'empty' && subtype.startsWith('project_')) {
    const fileType = subtype.replace('project_', '').toUpperCase() + '.md'
    return {
      id: `issue-${index}`,
      severity: 'warning',
      title: `Empty ${fileType}`,
      description: `Project has an empty or minimal ${fileType} file.`
    }
  }

  if (type === 'missing' && !subtype) {
    return {
      id: `issue-${index}`,
      severity: 'warning',
      title: `Missing ${target}`,
      description: `The file ${target} does not exist.`
    }
  }

  if (type === 'empty' && !subtype) {
    return {
      id: `issue-${index}`,
      severity: 'warning',
      title: `Empty ${target}`,
      description: `The file ${target} exists but is empty or too small.`
    }
  }

  if (type === 'not_indexed') {
    return {
      id: `issue-${index}`,
      severity: 'warning',
      title: `Not indexed: ${displayTarget}`,
      description: `Repository "${target}" has not been indexed yet.`
    }
  }

  if (type === 'empty_index') {
    return {
      id: `issue-${index}`,
      severity: 'warning',
      title: `Empty index: ${displayTarget}`,
      description: `Repository "${target}" index contains no files.`
    }
  }

  if (type === 'index_check_failed') {
    return {
      id: `issue-${index}`,
      severity: 'critical',
      title: `Index check failed`,
      description: `Failed to check index for "${target}".`
    }
  }

  // Default fallback
  return {
    id: `issue-${index}`,
    severity: 'info',
    title: type.replace(/_/g, ' ').replace(/^\w/, c => c.toUpperCase()),
    description: target || subtype || issueStr
  }
}

export function WorkspacePage({
  workspaces,
  projects,
  onAddProject,
  onDeleteWorkspace
}: WorkspacePageProps) {
  const { id } = useParams<{ id: string }>()
  const navigate = useNavigate()
  const [vibeFiles, setVibeFiles] = useState<VibeFile[]>([])
  const [issues, setIssues] = useState<ParsedIssue[]>([])
  const [generating, setGenerating] = useState(false)
  const [loading, setLoading] = useState(true)
  const [editingFile, setEditingFile] = useState<VibeFile | null>(null)
  const [autofixing, setAutofixing] = useState(false)
  const [autofixLog, setAutofixLog] = useState<string[]>([])
  const [autofixProgress, setAutofixProgress] = useState(0)
  const [autofixStep, setAutofixStep] = useState('')
  const [showAutofixLog, setShowAutofixLog] = useState(false)

  const workspace = id ? workspaces[id] : null

  // Fetch vibe files (fast)
  useEffect(() => {
    if (!id) return

    const loadVibeFiles = async () => {
      try {
        const vibeData = await fetchWorkspaceVibeFiles(id).catch(() => ({ files: [] }))
        setVibeFiles(vibeData.files || [])
      } catch (e) {
        console.error('Failed to load vibe files:', e)
      } finally {
        setLoading(false)
      }
    }

    loadVibeFiles()
    const interval = setInterval(loadVibeFiles, 10000) // Every 10s
    return () => clearInterval(interval)
  }, [id])

  // Fetch health issues (expensive - only once on mount)
  useEffect(() => {
    if (!id) return

    const loadHealth = async () => {
      try {
        const healthData = await fetchWorkspaceHealth(id).catch(() => ({ issues: [] }))
        const rawIssues: string[] = healthData.issues || []
        const parsed = rawIssues
          .filter((i) => typeof i === 'string' && i.trim())
          .map((i, idx) => parseIssue(i, idx))
        setIssues(parsed)
      } catch (e) {
        console.error('Failed to load health:', e)
      }
    }

    loadHealth()
    // Health check only every 30 seconds (expensive operation)
    const interval = setInterval(loadHealth, 30000)
    return () => clearInterval(interval)
  }, [id])

  const handleGenerateVibeFiles = async (): Promise<string> => {
    if (!id) return ''
    setGenerating(true)
    try {
      const res = await fetch(`/api/workspaces/${id}/regenerate-context`, {
        method: 'POST',
        credentials: 'include',
      })
      const data = await res.json()
      // Refresh vibe files
      const vibeData = await fetchWorkspaceVibeFiles(id)
      setVibeFiles(vibeData.files || [])
      return data.content || ''
    } catch (e) {
      console.error('Failed to generate:', e)
      return ''
    } finally {
      setGenerating(false)
    }
  }

  const handleSaveVibeFile = async (content: string) => {
    if (!id || !editingFile) return
    await updateVibeFile(id, editingFile.name, content)
    // Refresh vibe files
    const vibeData = await fetchWorkspaceVibeFiles(id)
    setVibeFiles(vibeData.files || [])
  }

  const handleOpenEditor = (file: VibeFile) => {
    setEditingFile(file)
  }

  const handleAutofix = async () => {
    if (!id) return
    setAutofixing(true)
    setShowAutofixLog(true)
    setAutofixLog([])
    setAutofixProgress(0)
    setAutofixStep('Connecting...')

    try {
      // Use Server-Sent Events for real-time progress
      const eventSource = new EventSource(`/api/workspaces/${id}/setup/stream`, {
        withCredentials: true
      })

      eventSource.onmessage = (event) => {
        try {
          const data = JSON.parse(event.data)
          const { type, message, progress, step } = data

          // Update progress
          if (typeof progress === 'number') {
            setAutofixProgress(progress)
          }
          if (step) {
            setAutofixStep(step)
          }

          // Add log entry based on type
          const prefix = type === 'success' ? '' :
                        type === 'error' ? '' :
                        type === 'warning' ? '⚠️ ' :
                        type === 'indexing' ? '📦 ' : ''

          setAutofixLog(prev => [...prev, `${prefix}${message}`])

          // Close on complete or error
          if (type === 'complete' || type === 'error') {
            eventSource.close()
            if (type === 'complete') {
              setAutofixProgress(100)
              setAutofixStep('done')
            }
            setAutofixing(false)

            // Refresh data after completion
            Promise.all([
              fetchWorkspaceVibeFiles(id).catch(() => ({ files: [] })),
              fetchWorkspaceHealth(id).catch(() => ({ issues: [] }))
            ]).then(([vibeData, healthData]) => {
              setVibeFiles(vibeData.files || [])
              const rawIssues: string[] = healthData.issues || []
              setIssues(rawIssues
                .filter((i) => typeof i === 'string' && i.trim())
                .map((i, idx) => parseIssue(i, idx)))
            })
          }
        } catch (e) {
          console.error('SSE parse error:', e)
        }
      }

      eventSource.onerror = () => {
        eventSource.close()
        setAutofixLog(prev => [...prev, '❌ Connection lost'])
        setAutofixing(false)
      }

    } catch (e) {
      setAutofixLog(prev => [...prev, `Failed: ${e instanceof Error ? e.message : 'Unknown error'}`])
      setAutofixing(false)
    }
  }

  if (!workspace) {
    return (
      <motion.div
        initial={{ opacity: 0 }}
        animate={{ opacity: 1 }}
        className="flex flex-col items-center justify-center min-h-[60vh] text-center"
      >
        <p className="text-gray-500 mb-4">Workspace not found</p>
        <Button variant="secondary" onClick={() => navigate('/')}>
          <ArrowLeft className="w-4 h-4" />
          Back to Overview
        </Button>
      </motion.div>
    )
  }

  const wsProjects = Object.values(projects).filter(
    p => (p.workspace_id || 'default') === workspace.id
  )

  // Calculate stats
  const totalRepos = wsProjects.reduce(
    (sum, p) => sum + Object.keys(p.repos || {}).length,
    0
  )
  const totalFiles = wsProjects.reduce((sum, p) => {
    return sum + (Object.values(p.repos || {}) as Repo[]).reduce(
      (rSum, r) => rSum + (r.file_count || 0),
      0
    )
  }, 0)
  const indexedRepos = wsProjects.reduce((sum, p) => {
    return sum + (Object.values(p.repos || {}) as Repo[]).filter(r => r.status === 'ready').length
  }, 0)

  // Check if any vibe file exists
  const hasVibeFiles = vibeFiles.some(f => f.exists)

  const getSeverityColor = (severity: string) => {
    switch (severity) {
      case 'critical': return 'text-error-600 bg-error-50 border-error-200'
      case 'warning': return 'text-warning-600 bg-warning-50 border-warning-200'
      default: return 'text-primary-600 bg-primary-50 border-primary-200'
    }
  }

  const getSeverityIcon = (severity: string) => {
    switch (severity) {
      case 'critical': return <AlertCircle className="w-5 h-5" />
      case 'warning': return <AlertTriangle className="w-5 h-5" />
      default: return <FileText className="w-5 h-5" />
    }
  }

  return (
    <motion.div
      initial={{ opacity: 0 }}
      animate={{ opacity: 1 }}
      transition={{ duration: 0.3 }}
      className="space-y-6"
    >
      {/* Header */}
      <div className="flex items-center justify-between">
        <div className="flex items-center gap-4">
          <button
            onClick={() => navigate('/')}
            className="w-10 h-10 rounded-lg bg-gray-100 hover:bg-gray-200 flex items-center justify-center transition-colors"
          >
            <ArrowLeft className="w-5 h-5 text-gray-600" />
          </button>
          <div>
            <h1 className="text-2xl font-bold text-gray-900">{workspace.name}</h1>
            <p className="text-sm text-gray-500">
              {wsProjects.length} project{wsProjects.length !== 1 ? 's' : ''} · {totalRepos} repos
            </p>
          </div>
        </div>
        <div className="flex items-center gap-2">
          <Button
            variant="secondary"
            size="sm"
            onClick={handleAutofix}
            disabled={autofixing || wsProjects.length === 0}
          >
            {autofixing ? (
              <Loader2 className="w-4 h-4 animate-spin" />
            ) : (
              <Wrench className="w-4 h-4" />
            )}
            Autofix
          </Button>
          <Button variant="ghost" size="sm">
            <Settings className="w-4 h-4" />
          </Button>
          <Button
            variant="ghost"
            size="sm"
            onClick={() => {
              if (confirm('Delete this workspace? This action cannot be undone.')) {
                onDeleteWorkspace(workspace.id)
                navigate('/')
              }
            }}
          >
            <Trash2 className="w-4 h-4 text-error-500" />
          </Button>
          <Button onClick={() => onAddProject(workspace.id)}>
            <Plus className="w-4 h-4" />
            Add Project
          </Button>
        </div>
      </div>

      {/* Stats Grid */}
      {(() => {
        // Calculate workspace readiness
        const avgReadiness = wsProjects.length > 0
          ? Math.round(wsProjects.reduce((sum, p) => sum + (p.readiness || 0), 0) / wsProjects.length)
          : 0
        return null
      })()}
      <div className="grid grid-cols-1 md:grid-cols-5 gap-4">
        {[
          { label: 'Readiness', value: `${wsProjects.length > 0 ? Math.round(wsProjects.reduce((sum, p) => sum + (p.readiness || 0), 0) / wsProjects.length) : 0}%`, icon: CheckCircle2, color: 'success', isReadiness: true },
          { label: 'Projects', value: wsProjects.length, icon: GitBranch, color: 'primary' },
          { label: 'Repositories', value: totalRepos, icon: Database, color: 'purple' },
          { label: 'Indexed', value: `${indexedRepos}/${totalRepos}`, icon: CheckCircle2, color: 'success' },
          { label: 'Files', value: totalFiles.toLocaleString(), icon: FileCode, color: 'blue' },
        ].map((stat, i) => (
          <motion.div
            key={stat.label}
            initial={{ opacity: 0, y: 20 }}
            animate={{ opacity: 1, y: 0 }}
            transition={{ delay: i * 0.05 }}
          >
            <Card>
              <CardBody className="py-4">
                <div className="flex items-center justify-between">
                  <div>
                    <p className="text-xs font-medium text-gray-500 uppercase tracking-wide">{stat.label}</p>
                    <p className="text-2xl font-bold text-gray-900 mt-1">{stat.value}</p>
                  </div>
                  <div className={cn(
                    'w-10 h-10 rounded-xl flex items-center justify-center',
                    stat.color === 'primary' && 'bg-primary-50',
                    stat.color === 'purple' && 'bg-purple-100',
                    stat.color === 'success' && 'bg-success-50',
                    stat.color === 'blue' && 'bg-blue-100'
                  )}>
                    <stat.icon className={cn(
                      'w-5 h-5',
                      stat.color === 'primary' && 'text-primary-600',
                      stat.color === 'purple' && 'text-purple-600',
                      stat.color === 'success' && 'text-success-600',
                      stat.color === 'blue' && 'text-primary-600'
                    )} />
                  </div>
                </div>
              </CardBody>
            </Card>
          </motion.div>
        ))}
      </div>

      {/* Warnings/Health Issues */}
      {issues.length > 0 && (
        <motion.div
          initial={{ opacity: 0, y: 20 }}
          animate={{ opacity: 1, y: 0 }}
        >
          <Card className="border-warning-200">
            <CardHeader>
              <CardTitle className="flex items-center gap-2">
                <AlertTriangle className="w-5 h-5 text-warning-500" />
                Issues ({issues.length})
              </CardTitle>
            </CardHeader>
            <CardBody className="pt-0 space-y-2">
              {issues.map((issue) => (
                <div
                  key={issue.id}
                  className={cn(
                    'flex items-start gap-3 p-3 rounded-lg border',
                    getSeverityColor(issue.severity)
                  )}
                >
                  <div className="mt-0.5 flex-shrink-0">
                    {getSeverityIcon(issue.severity)}
                  </div>
                  <div className="flex-1 min-w-0">
                    <p className="font-medium">{issue.title}</p>
                    <p className="text-sm opacity-80 mt-0.5">{issue.description}</p>
                  </div>
                </div>
              ))}
            </CardBody>
          </Card>
        </motion.div>
      )}

      {/* Two-column layout: Vibe Files & Projects */}
      <div className="grid grid-cols-1 lg:grid-cols-3 gap-6">
        {/* Vibe Files */}
        <motion.div
          initial={{ opacity: 0, y: 20 }}
          animate={{ opacity: 1, y: 0 }}
          className="lg:col-span-1"
        >
          <Card>
            <CardHeader>
              <CardTitle className="flex items-center gap-2">
                <FileText className="w-5 h-5 text-primary-500" />
                Vibe Files
              </CardTitle>
              {!hasVibeFiles && wsProjects.length > 0 && (
                <Button
                  size="sm"
                  onClick={handleGenerateVibeFiles}
                  disabled={generating}
                >
                  {generating ? (
                    <Loader2 className="w-4 h-4 animate-spin" />
                  ) : (
                    <>
                      <Sparkles className="w-4 h-4" />
                      Generate
                    </>
                  )}
                </Button>
              )}
              {hasVibeFiles && (
                <Button
                  size="sm"
                  variant="ghost"
                  onClick={handleGenerateVibeFiles}
                  disabled={generating}
                >
                  {generating ? (
                    <Loader2 className="w-4 h-4 animate-spin" />
                  ) : (
                    <RefreshCw className="w-4 h-4" />
                  )}
                </Button>
              )}
            </CardHeader>
            <CardBody className="pt-0 space-y-2">
              {loading ? (
                <div className="flex items-center justify-center py-8">
                  <Loader2 className="w-6 h-6 animate-spin text-gray-400" />
                </div>
              ) : vibeFiles.length === 0 ? (
                <div className="text-center py-6">
                  <FileText className="w-8 h-8 text-gray-300 mx-auto mb-2" />
                  <p className="text-sm text-gray-500">No vibe files yet</p>
                  {wsProjects.length > 0 && (
                    <Button
                      size="sm"
                      className="mt-3"
                      onClick={handleGenerateVibeFiles}
                      disabled={generating}
                    >
                      {generating ? (
                        <Loader2 className="w-4 h-4 animate-spin" />
                      ) : (
                        <>
                          <Sparkles className="w-4 h-4" />
                          Auto-Generate
                        </>
                      )}
                    </Button>
                  )}
                  {wsProjects.length === 0 && (
                    <p className="text-xs text-gray-400 mt-2">Add a project first</p>
                  )}
                </div>
              ) : (
                <>
                  {vibeFiles.map(file => (
                    <div
                      key={file.name}
                      className={cn(
                        'flex items-center gap-3 p-3 rounded-lg transition-colors cursor-pointer',
                        file.exists
                          ? 'bg-gray-50 hover:bg-gray-100'
                          : 'bg-gray-50/50 hover:bg-gray-100'
                      )}
                      onClick={() => handleOpenEditor(file)}
                    >
                      <div className={cn(
                        'w-8 h-8 rounded-lg flex items-center justify-center',
                        file.exists ? 'bg-success-50' : 'bg-gray-100'
                      )}>
                        <FileText className={cn(
                          'w-4 h-4',
                          file.exists ? 'text-success-600' : 'text-gray-400'
                        )} />
                      </div>
                      <div className="flex-1 min-w-0">
                        <p className={cn(
                          'font-medium text-sm',
                          file.exists ? 'text-gray-900' : 'text-gray-400'
                        )}>
                          {file.name}
                        </p>
                        <p className="text-xs text-gray-500">
                          {file.exists ? `${(file.size || 0).toLocaleString()} bytes` : 'Click to create'}
                        </p>
                      </div>
                      {file.exists ? (
                        <Edit3 className="w-4 h-4 text-gray-400" />
                      ) : (
                        <Button
                          size="sm"
                          variant="ghost"
                          onClick={handleGenerateVibeFiles}
                          disabled={generating}
                        >
                          {generating ? (
                            <Loader2 className="w-3 h-3 animate-spin" />
                          ) : (
                            <Sparkles className="w-3 h-3" />
                          )}
                        </Button>
                      )}
                    </div>
                  ))}
                </>
              )}
            </CardBody>
          </Card>
        </motion.div>

        {/* Projects */}
        <motion.div
          initial={{ opacity: 0, y: 20 }}
          animate={{ opacity: 1, y: 0 }}
          className="lg:col-span-2"
        >
          <Card>
            <CardHeader>
              <CardTitle className="flex items-center gap-2">
                <GitBranch className="w-5 h-5 text-primary-500" />
                Projects
              </CardTitle>
              <Button size="sm" onClick={() => onAddProject(workspace.id)}>
                <Plus className="w-4 h-4" />
                Add
              </Button>
            </CardHeader>
            <CardBody className="pt-0">
              {wsProjects.length === 0 ? (
                <div className="text-center py-8">
                  <div className="w-12 h-12 bg-gray-100 rounded-xl flex items-center justify-center mx-auto mb-3">
                    <GitBranch className="w-6 h-6 text-gray-400" />
                  </div>
                  <p className="text-gray-500 text-sm">No projects yet</p>
                  <Button
                    size="sm"
                    className="mt-3"
                    onClick={() => onAddProject(workspace.id)}
                  >
                    <Plus className="w-4 h-4" />
                    Add Project
                  </Button>
                </div>
              ) : (
                <div className="space-y-2">
                  {wsProjects.map((project, i) => {
                    const repoCount = Object.keys(project.repos || {}).length
                    const readyRepos = (Object.values(project.repos || {}) as Repo[]).filter(
                      r => r.status === 'ready'
                    ).length
                    const isIndexing = project.status === 'indexing'
                    const readiness = project.readiness || 0

                    return (
                      <motion.div
                        key={project.id}
                        initial={{ opacity: 0, x: -10 }}
                        animate={{ opacity: 1, x: 0 }}
                        transition={{ delay: i * 0.03 }}
                        className="flex items-center gap-3 p-3 rounded-lg bg-gray-50 hover:bg-gray-100 cursor-pointer transition-colors"
                        onClick={() => navigate(`/project/${project.id}`)}
                      >
                        <div className="w-10 h-10 bg-gradient-to-br from-primary-100 to-blue-100 rounded-xl flex items-center justify-center relative">
                          <GitBranch className="w-5 h-5 text-primary-600" />
                          {/* Readiness ring */}
                          <svg className="absolute inset-0 w-10 h-10 -rotate-90">
                            <circle
                              cx="20" cy="20" r="16"
                              fill="none"
                              stroke="currentColor"
                              strokeWidth="2"
                              className="text-gray-200"
                            />
                            <circle
                              cx="20" cy="20" r="16"
                              fill="none"
                              stroke="currentColor"
                              strokeWidth="2"
                              strokeDasharray={`${readiness * 1.0} 100`}
                              className={readiness >= 100 ? 'text-success-500' : readiness > 0 ? 'text-warning-500' : 'text-gray-300'}
                            />
                          </svg>
                        </div>
                        <div className="flex-1 min-w-0">
                          <p className="font-medium text-gray-900">{project.name}</p>
                          <p className="text-xs text-gray-500">
                            {repoCount} repo{repoCount !== 1 ? 's' : ''}
                            {repoCount > 0 && ` · ${readyRepos}/${repoCount} indexed`}
                          </p>
                        </div>
                        <div className="flex items-center gap-2">
                          <span className="text-sm font-semibold text-gray-700">{readiness}%</span>
                          {isIndexing ? (
                            <Loader2 className="w-4 h-4 text-warning-500 animate-spin" />
                          ) : readiness >= 100 ? (
                            <Badge variant="success">Ready</Badge>
                          ) : readiness > 0 ? (
                            <Badge variant="warning">Partial</Badge>
                          ) : (
                            <Badge variant="default">Pending</Badge>
                          )}
                        </div>
                      </motion.div>
                    )
                  })}
                </div>
              )}
            </CardBody>
          </Card>
        </motion.div>
      </div>

      {/* Vibe File Editor Modal */}
      <VibeFileEditor
        isOpen={!!editingFile}
        workspaceId={workspace.id}
        filename={editingFile?.name || ''}
        initialContent={editingFile?.content || ''}
        onClose={() => setEditingFile(null)}
        onSave={handleSaveVibeFile}
        onGenerate={editingFile?.name === 'CLAUDE.md' ? handleGenerateVibeFiles : undefined}
      />

      {/* Autofix Log Modal */}
      {showAutofixLog && (
        <>
          <motion.div
            initial={{ opacity: 0 }}
            animate={{ opacity: 1 }}
            className="fixed inset-0 bg-black/50 backdrop-blur-sm z-50"
            onClick={() => !autofixing && setShowAutofixLog(false)}
          />
          <motion.div
            initial={{ opacity: 0, scale: 0.95, y: 20 }}
            animate={{ opacity: 1, scale: 1, y: 0 }}
            className="fixed inset-4 md:inset-10 lg:inset-20 flex items-center justify-center z-50"
          >
            <div className="bg-white rounded-2xl shadow-2xl w-full max-w-2xl max-h-[80vh] flex flex-col overflow-hidden">
              {/* Header */}
              <div className="px-6 py-4 border-b border-gray-100">
                <div className="flex items-center justify-between mb-3">
                  <div className="flex items-center gap-3">
                    <div className={cn(
                      'w-10 h-10 rounded-xl flex items-center justify-center',
                      autofixing ? 'bg-primary-100' : 'bg-success-50'
                    )}>
                      {autofixing ? (
                        <Loader2 className="w-5 h-5 text-primary-600 animate-spin" />
                      ) : (
                        <CheckCircle2 className="w-5 h-5 text-success-600" />
                      )}
                    </div>
                    <div>
                      <h2 className="text-lg font-semibold text-gray-900">
                        {autofixing ? 'Running Autofix...' : 'Autofix Complete'}
                      </h2>
                      <p className="text-sm text-gray-500">
                        {autofixing ? autofixStep || 'Initializing...' : 'All tasks completed'}
                      </p>
                    </div>
                  </div>
                  {!autofixing && (
                    <button
                      onClick={() => setShowAutofixLog(false)}
                      className="w-8 h-8 rounded-lg hover:bg-gray-100 flex items-center justify-center"
                    >
                      <X className="w-5 h-5 text-gray-400" />
                    </button>
                  )}
                </div>
                {/* Progress Bar */}
                <div className="relative h-2 bg-gray-200 rounded-full overflow-hidden">
                  <motion.div
                    className={cn(
                      'absolute inset-y-0 left-0 rounded-full',
                      autofixProgress >= 100 ? 'bg-success-500' : 'bg-primary-500'
                    )}
                    initial={{ width: 0 }}
                    animate={{ width: `${autofixProgress}%` }}
                    transition={{ duration: 0.3, ease: 'easeOut' }}
                  />
                </div>
                <div className="flex justify-between mt-1 text-xs text-gray-500">
                  <span>{autofixStep.startsWith('repo:') ? `Indexing: ${autofixStep.slice(5)}` : autofixStep}</span>
                  <span>{autofixProgress}%</span>
                </div>
              </div>
              <div className="flex-1 overflow-auto p-4 bg-gray-900">
                <div className="font-mono text-sm text-gray-300 space-y-1">
                  {autofixLog.map((line, i) => (
                    <div key={i} className={cn(
                      'flex items-start gap-2',
                      line.includes('✓') && 'text-green-400',
                      line.includes('✗') && 'text-red-400',
                      line.includes('Error') && 'text-red-400',
                      line.includes('WARNING') && 'text-yellow-400'
                    )}>
                      <Terminal className="w-4 h-4 mt-0.5 text-gray-500 flex-shrink-0" />
                      <span>{line}</span>
                    </div>
                  ))}
                  {autofixing && (
                    <div className="flex items-center gap-2 text-gray-500">
                      <Loader2 className="w-4 h-4 animate-spin" />
                      <span>Processing...</span>
                    </div>
                  )}
                </div>
              </div>
              {!autofixing && (
                <div className="px-6 py-4 border-t border-gray-100 bg-gray-50">
                  <Button className="w-full" onClick={() => setShowAutofixLog(false)}>
                    Done
                  </Button>
                </div>
              )}
            </div>
          </motion.div>
        </>
      )}
    </motion.div>
  )
}
