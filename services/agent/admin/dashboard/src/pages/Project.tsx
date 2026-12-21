import { useParams, useNavigate } from 'react-router-dom'
import { useState, useEffect } from 'react'
import { motion } from 'framer-motion'
import {
  ArrowLeft,
  Plus,
  GitBranch,
  Settings,
  Trash2,
  ExternalLink,
  RefreshCw,
  CheckCircle2,
  Loader2,
  Clock,
  FileCode,
  Database,
  FileText,
  Edit3,
  Sparkles,
  Target
} from 'lucide-react'
import type { Workspace, Project as ProjectType, Repo, VibeFile } from '@/lib/api'
import { fetchProjectVibeFiles, updateProjectVibeFile, regenerateProjectContext } from '@/lib/api'
import { Button } from '@/components/ui/button'
import { Card, CardHeader, CardTitle, CardBody } from '@/components/ui/card'
import { Badge } from '@/components/ui/badge'
import { VibeFileEditor } from '@/components/VibeFileEditor'
import { cn } from '@/lib/utils'

interface ProjectPageProps {
  workspaces: Record<string, Workspace>
  projects: Record<string, ProjectType>
  onAddRepo: (projectId: string) => void
  onReindex: (projectId: string) => void
  onDeleteProject: (projectId: string) => void
}

export function ProjectPage({
  workspaces,
  projects,
  onAddRepo,
  onReindex,
  onDeleteProject
}: ProjectPageProps) {
  const { id } = useParams<{ id: string }>()
  const navigate = useNavigate()
  const [vibeFiles, setVibeFiles] = useState<VibeFile[]>([])
  const [vibeLoading, setVibeLoading] = useState(true)
  const [editingFile, setEditingFile] = useState<VibeFile | null>(null)
  const [generating, setGenerating] = useState(false)
  const [domainUrls, setDomainUrls] = useState<string[]>([])
  const [newDomain, setNewDomain] = useState('')
  const [domainSaving, setDomainSaving] = useState(false)

  const project = id ? projects[id] : null
  const workspace = project ? workspaces[project.workspace_id || 'default'] : null

  // Fetch vibe files + domain URLs once on load
  useEffect(() => {
    if (!id) return

    const loadVibeFiles = async () => {
      try {
        const data = await fetchProjectVibeFiles(id).catch(() => ({ files: [] }))
        setVibeFiles(data.files || [])
      } catch (e) {
        console.error('Failed to load vibe files:', e)
      } finally {
        setVibeLoading(false)
      }
    }

    const loadDomains = async () => {
      try {
        const token = localStorage.getItem('admin_token') || ''
        const r = await fetch(`/api/projects/${id}/domains`, { headers: { 'x-admin-token': token } })
        if (r.ok) {
          const data = await r.json()
          setDomainUrls(data.domain_urls || [])
        }
      } catch {}
    }

    loadVibeFiles()
    loadDomains()
  }, [id])

  const saveDomainUrls = async (urls: string[]) => {
    if (!id) return
    setDomainSaving(true)
    try {
      const token = localStorage.getItem('admin_token') || ''
      const r = await fetch(`/api/projects/${id}/domains`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json', 'x-admin-token': token },
        body: JSON.stringify({ domain_urls: urls }),
      })
      if (r.ok) {
        const data = await r.json()
        setDomainUrls(data.domain_urls || urls)
        // Backend auto-regenerates vibe files — just refresh after a short delay
        setTimeout(async () => {
          try {
            const vibeData = await fetchProjectVibeFiles(id)
            setVibeFiles(vibeData.files || [])
          } catch {}
        }, 3000)
      }
    } catch {}
    finally { setDomainSaving(false) }
  }

  const addDomain = () => {
    const d = newDomain.trim().replace(/^https?:\/\//, '').replace(/\/+$/, '')
    if (d && !domainUrls.includes(d)) {
      const updated = [...domainUrls, d]
      setDomainUrls(updated)
      saveDomainUrls(updated)
      setNewDomain('')
    }
  }

  const removeDomain = (domain: string) => {
    const updated = domainUrls.filter(d => d !== domain)
    setDomainUrls(updated)
    saveDomainUrls(updated)
  }

  const handleGenerateVibeFiles = async (): Promise<string> => {
    if (!id) return ''
    setGenerating(true)
    try {
      const result = await regenerateProjectContext(id)
      setVibeFiles(result.files || [])
      // Return CLAUDE.md content for the editor
      const claudeFile = result.files?.find(f => f.name === 'CLAUDE.md')
      return claudeFile?.content || ''
    } catch (e) {
      console.error('Failed to generate:', e)
      return ''
    } finally {
      setGenerating(false)
    }
  }

  const handleSaveVibeFile = async (content: string) => {
    if (!id || !editingFile) return
    await updateProjectVibeFile(id, editingFile.name, content)
    // Refresh vibe files
    const data = await fetchProjectVibeFiles(id)
    setVibeFiles(data.files || [])
  }

  const handleOpenEditor = (file: VibeFile) => {
    setEditingFile(file)
  }

  const hasVibeFiles = vibeFiles.some(f => f.exists)

  if (!project) {
    return (
      <motion.div
        initial={{ opacity: 0 }}
        animate={{ opacity: 1 }}
        className="flex flex-col items-center justify-center min-h-[60vh] text-center"
      >
        <p className="text-gray-500 mb-4">Project not found</p>
        <Button variant="secondary" onClick={() => navigate('/')}>
          <ArrowLeft className="w-4 h-4" />
          Back to Overview
        </Button>
      </motion.div>
    )
  }

  const repos: [string, Repo][] = Object.entries(project.repos || {})
  const status = project.status || 'pending'

  const getStatusBadge = (status: string) => {
    switch (status) {
      case 'ready':
        return <Badge variant="success">Ready</Badge>
      case 'indexing':
        return <Badge variant="warning">Indexing</Badge>
      case 'error':
        return <Badge variant="error">Error</Badge>
      default:
        return <Badge variant="default">Pending</Badge>
    }
  }

  const getRepoStatusIcon = (status: string) => {
    switch (status) {
      case 'ready':
        return <CheckCircle2 className="w-4 h-4 text-success-500" />
      case 'indexing':
        return <Loader2 className="w-4 h-4 text-warning-500 animate-spin" />
      case 'error':
        return <span className="w-4 h-4 text-error-500">!</span>
      default:
        return <Clock className="w-4 h-4 text-gray-400" />
    }
  }

  return (
    <motion.div
      initial={{ opacity: 0 }}
      animate={{ opacity: 1 }}
      transition={{ duration: 0.3 }}
    >
      {/* Breadcrumb */}
      <div className="flex items-center gap-2 text-sm text-gray-500 mb-4">
        <button onClick={() => navigate('/')} className="hover:text-primary-600 transition-colors">
          Overview
        </button>
        <span>/</span>
        {workspace && (
          <>
            <button
              onClick={() => navigate(`/workspace/${workspace.id}`)}
              className="hover:text-primary-600 transition-colors"
            >
              {workspace.name}
            </button>
            <span>/</span>
          </>
        )}
        <span className="text-gray-900 font-medium">{project.name}</span>
      </div>

      {/* Header */}
      <div className="flex items-center justify-between mb-8">
        <div className="flex items-center gap-4">
          <button
            onClick={() => workspace ? navigate(`/workspace/${workspace.id}`) : navigate('/')}
            className="w-10 h-10 rounded-lg bg-gray-100 hover:bg-gray-200 flex items-center justify-center transition-colors"
          >
            <ArrowLeft className="w-5 h-5 text-gray-600" />
          </button>
          <div>
            <div className="flex items-center gap-3">
              <h1 className="text-2xl font-bold text-gray-900">{project.name}</h1>
              {getStatusBadge(status)}
            </div>
            <p className="text-sm text-gray-500">
              {repos.length} repositor{repos.length !== 1 ? 'ies' : 'y'}
              {status === 'indexing' && project.progress_percent !== undefined && (
                <span className="ml-2">· {project.progress_percent}% indexed</span>
              )}
            </p>
          </div>
        </div>
        <div className="flex items-center gap-2">
          <Button
            variant="secondary"
            size="sm"
            onClick={() => onReindex(project.id)}
            disabled={status === 'indexing'}
          >
            <RefreshCw className={cn("w-4 h-4", status === 'indexing' && 'animate-spin')} />
            Re-index
          </Button>
          <Button variant="ghost" size="sm">
            <Settings className="w-4 h-4" />
          </Button>
          <Button
            variant="ghost"
            size="sm"
            onClick={() => {
              if (confirm('Delete this project? This action cannot be undone.')) {
                const wsId = project.workspace_id || 'default'
                onDeleteProject(project.id)
                navigate(`/workspace/${wsId}`)
              }
            }}
          >
            <Trash2 className="w-4 h-4 text-error-500" />
          </Button>
          <Button onClick={() => onAddRepo(project.id)}>
            <Plus className="w-4 h-4" />
            Add Repository
          </Button>
        </div>
      </div>

      {/* Progress Bar (if indexing) */}
      {status === 'indexing' && project.progress_percent !== undefined && (
        <motion.div
          initial={{ opacity: 0, y: -10 }}
          animate={{ opacity: 1, y: 0 }}
          className="mb-6"
        >
          <Card className="border-warning-200 bg-warning-50/50">
            <CardBody className="py-4">
              <div className="flex items-center gap-3 mb-2">
                <Loader2 className="w-4 h-4 text-warning-600 animate-spin" />
                <span className="text-sm font-medium text-warning-700">
                  Indexing in progress...
                </span>
                <span className="text-sm text-warning-600 ml-auto">
                  {project.progress_percent}%
                </span>
              </div>
              <div className="w-full bg-warning-200 rounded-full h-2">
                <motion.div
                  className="bg-warning-500 h-2 rounded-full"
                  initial={{ width: 0 }}
                  animate={{ width: `${project.progress_percent}%` }}
                  transition={{ duration: 0.5 }}
                />
              </div>
              {project.current_operation && (
                <p className="text-xs text-warning-600 mt-2">
                  {project.current_operation}
                </p>
              )}
            </CardBody>
          </Card>
        </motion.div>
      )}

      {/* Readiness Breakdown */}
      <motion.div
        initial={{ opacity: 0, y: 20 }}
        animate={{ opacity: 1, y: 0 }}
        transition={{ delay: 0.1 }}
        className="mb-6"
      >
        <Card>
          <CardBody>
            <div className="flex items-center gap-4 mb-4">
              <div className="w-16 h-16 relative">
                <svg className="w-16 h-16 -rotate-90">
                  <circle
                    cx="32" cy="32" r="28"
                    fill="none"
                    stroke="currentColor"
                    strokeWidth="6"
                    className="text-gray-200"
                  />
                  <circle
                    cx="32" cy="32" r="28"
                    fill="none"
                    stroke="currentColor"
                    strokeWidth="6"
                    strokeDasharray={`${(project.readiness || 0) * 1.76} 176`}
                    strokeLinecap="round"
                    className={(project.readiness || 0) >= 100 ? 'text-success-500' : (project.readiness || 0) > 0 ? 'text-warning-500' : 'text-gray-300'}
                  />
                </svg>
                <div className="absolute inset-0 flex items-center justify-center">
                  <span className="text-lg font-bold text-gray-900">{project.readiness || 0}%</span>
                </div>
              </div>
              <div>
                <div className="flex items-center gap-2">
                  <Target className="w-5 h-5 text-primary-500" />
                  <h3 className="font-semibold text-gray-900">Project Readiness</h3>
                  <Badge variant={
                    (project.readiness || 0) >= 100 ? 'success' :
                    (project.readiness || 0) > 0 ? 'warning' : 'default'
                  }>
                    {(project.readiness || 0) >= 100 ? 'Ready' : (project.readiness || 0) > 0 ? 'Partial' : 'Pending'}
                  </Badge>
                </div>
                <p className="text-sm text-gray-500 mt-1">
                  AI readiness based on indexing (60%) and context files (40%)
                </p>
              </div>
            </div>

            {/* Breakdown Grid */}
            <div className="grid grid-cols-1 md:grid-cols-5 gap-3">
              {/* Indexing */}
              <div className={cn(
                'p-3 rounded-lg',
                project.readiness_breakdown?.indexing?.status === 'ready' ? 'bg-success-50' : 'bg-gray-50'
              )}>
                <div className="flex items-center justify-between mb-2">
                  <span className="text-xs font-medium text-gray-600">Indexing</span>
                  <span className={cn(
                    'text-xs font-bold',
                    project.readiness_breakdown?.indexing?.status === 'ready' ? 'text-success-600' : 'text-gray-400'
                  )}>
                    {project.readiness_breakdown?.indexing?.current || 0}/{project.readiness_breakdown?.indexing?.max || 60}%
                  </span>
                </div>
                <div className="w-full bg-gray-200 rounded-full h-1.5">
                  <div
                    className={cn(
                      'h-1.5 rounded-full transition-all',
                      project.readiness_breakdown?.indexing?.status === 'ready' ? 'bg-success-500' : 'bg-gray-300'
                    )}
                    style={{ width: `${((project.readiness_breakdown?.indexing?.current || 0) / 60) * 100}%` }}
                  />
                </div>
              </div>

              {/* CLAUDE.md */}
              <div className={cn(
                'p-3 rounded-lg',
                project.readiness_breakdown?.claude_md?.exists ? 'bg-success-50' : 'bg-gray-50'
              )}>
                <div className="flex items-center justify-between mb-2">
                  <span className="text-xs font-medium text-gray-600">CLAUDE.md</span>
                  <span className={cn(
                    'text-xs font-bold',
                    project.readiness_breakdown?.claude_md?.exists ? 'text-success-600' : 'text-gray-400'
                  )}>
                    {project.readiness_breakdown?.claude_md?.exists ? '10' : '0'}/10%
                  </span>
                </div>
                <div className="w-full bg-gray-200 rounded-full h-1.5">
                  <div
                    className={cn(
                      'h-1.5 rounded-full transition-all',
                      project.readiness_breakdown?.claude_md?.exists ? 'bg-success-500' : 'bg-gray-300'
                    )}
                    style={{ width: project.readiness_breakdown?.claude_md?.exists ? '100%' : '0%' }}
                  />
                </div>
              </div>

              {/* AGENTS.md */}
              <div className={cn(
                'p-3 rounded-lg',
                project.readiness_breakdown?.agents_md?.exists ? 'bg-success-50' : 'bg-gray-50'
              )}>
                <div className="flex items-center justify-between mb-2">
                  <span className="text-xs font-medium text-gray-600">AGENTS.md</span>
                  <span className={cn(
                    'text-xs font-bold',
                    project.readiness_breakdown?.agents_md?.exists ? 'text-success-600' : 'text-gray-400'
                  )}>
                    {project.readiness_breakdown?.agents_md?.exists ? '10' : '0'}/10%
                  </span>
                </div>
                <div className="w-full bg-gray-200 rounded-full h-1.5">
                  <div
                    className={cn(
                      'h-1.5 rounded-full transition-all',
                      project.readiness_breakdown?.agents_md?.exists ? 'bg-success-500' : 'bg-gray-300'
                    )}
                    style={{ width: project.readiness_breakdown?.agents_md?.exists ? '100%' : '0%' }}
                  />
                </div>
              </div>

              {/* SKILLS.md */}
              <div className={cn(
                'p-3 rounded-lg',
                project.readiness_breakdown?.skills_md?.exists ? 'bg-success-50' : 'bg-gray-50'
              )}>
                <div className="flex items-center justify-between mb-2">
                  <span className="text-xs font-medium text-gray-600">SKILLS.md</span>
                  <span className={cn(
                    'text-xs font-bold',
                    project.readiness_breakdown?.skills_md?.exists ? 'text-success-600' : 'text-gray-400'
                  )}>
                    {project.readiness_breakdown?.skills_md?.exists ? '10' : '0'}/10%
                  </span>
                </div>
                <div className="w-full bg-gray-200 rounded-full h-1.5">
                  <div
                    className={cn(
                      'h-1.5 rounded-full transition-all',
                      project.readiness_breakdown?.skills_md?.exists ? 'bg-success-500' : 'bg-gray-300'
                    )}
                    style={{ width: project.readiness_breakdown?.skills_md?.exists ? '100%' : '0%' }}
                  />
                </div>
              </div>

              {/* README.md */}
              <div className={cn(
                'p-3 rounded-lg',
                project.readiness_breakdown?.readme_md?.exists ? 'bg-success-50' : 'bg-gray-50'
              )}>
                <div className="flex items-center justify-between mb-2">
                  <span className="text-xs font-medium text-gray-600">README.md</span>
                  <span className={cn(
                    'text-xs font-bold',
                    project.readiness_breakdown?.readme_md?.exists ? 'text-success-600' : 'text-gray-400'
                  )}>
                    {project.readiness_breakdown?.readme_md?.exists ? '10' : '0'}/10%
                  </span>
                </div>
                <div className="w-full bg-gray-200 rounded-full h-1.5">
                  <div
                    className={cn(
                      'h-1.5 rounded-full transition-all',
                      project.readiness_breakdown?.readme_md?.exists ? 'bg-success-500' : 'bg-gray-300'
                    )}
                    style={{ width: project.readiness_breakdown?.readme_md?.exists ? '100%' : '0%' }}
                  />
                </div>
              </div>
            </div>
          </CardBody>
        </Card>
      </motion.div>

      {/* Domain URLs */}
      <motion.div initial={{ opacity: 0, y: 10 }} animate={{ opacity: 1, y: 0 }} transition={{ delay: 0.15 }}>
        <Card className="mb-6">
          <CardBody>
            <div className="flex items-center justify-between mb-3">
              <div>
                <h3 className="font-semibold text-gray-900">Domain URLs</h3>
                <p className="text-xs text-gray-500">When a user pastes a link, the agent instantly routes to this project.</p>
              </div>
              {domainSaving && <Loader2 className="w-4 h-4 animate-spin text-blue-500" />}
            </div>
            <div className="flex flex-wrap gap-2 mb-3">
              {domainUrls.map((d) => (
                <span key={d} className="inline-flex items-center gap-1.5 rounded-full bg-blue-50 px-3 py-1 text-sm text-blue-700 border border-blue-100">
                  <ExternalLink className="w-3 h-3" />
                  {d}
                  <button onClick={() => removeDomain(d)} className="ml-1 text-blue-400 hover:text-red-500 transition-colors">&times;</button>
                </span>
              ))}
              {domainUrls.length === 0 && <span className="text-sm text-gray-400">No domains configured — add your project's URLs</span>}
            </div>
            <div className="flex gap-2">
              <input
                type="text"
                value={newDomain}
                onChange={(e) => setNewDomain(e.target.value)}
                onKeyDown={(e) => e.key === 'Enter' && addDomain()}
                placeholder="e.g. v1.example-academy.test"
                className="flex-1 rounded-lg border border-gray-200 px-3 py-1.5 text-sm focus:border-blue-300 focus:outline-none focus:ring-1 focus:ring-blue-300"
              />
              <Button size="sm" onClick={addDomain} disabled={!newDomain.trim() || domainSaving}>
                <Plus className="w-3 h-3" />
                Add
              </Button>
            </div>
          </CardBody>
        </Card>
      </motion.div>

      {/* Repositories */}
      {repos.length === 0 ? (
        <motion.div
          initial={{ opacity: 0, y: 20 }}
          animate={{ opacity: 1, y: 0 }}
          className="text-center py-16"
        >
          <div className="w-16 h-16 bg-gray-100 rounded-2xl flex items-center justify-center mx-auto mb-4">
            <GitBranch className="w-8 h-8 text-gray-400" />
          </div>
          <h3 className="text-lg font-semibold text-gray-900 mb-2">No repositories yet</h3>
          <p className="text-gray-500 mb-6 max-w-md mx-auto">
            Add a repository to start indexing code and enable AI-powered understanding.
          </p>
          <Button onClick={() => onAddRepo(project.id)}>
            <Plus className="w-4 h-4" />
            Add Repository
          </Button>
        </motion.div>
      ) : (
        <div className="space-y-3">
          <h2 className="text-lg font-semibold text-gray-900 mb-4">Repositories</h2>
          {repos.map(([name, repo], i) => (
            <motion.div
              key={name}
              initial={{ opacity: 0, x: -20 }}
              animate={{ opacity: 1, x: 0 }}
              transition={{ delay: i * 0.05 }}
            >
              <Card>
                <CardBody className="flex items-center gap-4">
                  <div className="w-12 h-12 bg-gradient-to-br from-gray-100 to-gray-200 rounded-xl flex items-center justify-center">
                    <GitBranch className="w-6 h-6 text-gray-600" />
                  </div>

                  <div className="flex-1 min-w-0">
                    <div className="flex items-center gap-2">
                      <h3 className="font-semibold text-gray-900 truncate">{name}</h3>
                      {repo.url && (
                        <a
                          href={repo.url}
                          target="_blank"
                          rel="noopener noreferrer"
                          className="text-gray-400 hover:text-primary-600 transition-colors"
                          onClick={e => e.stopPropagation()}
                        >
                          <ExternalLink className="w-4 h-4" />
                        </a>
                      )}
                    </div>
                    <div className="flex items-center gap-4 text-sm text-gray-500">
                      {repo.branch && (
                        <span className="flex items-center gap-1">
                          <GitBranch className="w-3 h-3" />
                          {repo.branch}
                        </span>
                      )}
                      {repo.file_count !== undefined && (
                        <span className="flex items-center gap-1">
                          <FileCode className="w-3 h-3" />
                          {repo.file_count} files
                        </span>
                      )}
                      {repo.indexed_at && (
                        <span className="flex items-center gap-1">
                          <Database className="w-3 h-3" />
                          Indexed {new Date(repo.indexed_at).toLocaleDateString()}
                        </span>
                      )}
                    </div>
                  </div>

                  {/* Progress or Status */}
                  {repo.status === 'indexing' && repo.progress_percent !== undefined ? (
                    <div className="flex items-center gap-3 min-w-[120px]">
                      <div className="flex-1 bg-gray-200 rounded-full h-1.5">
                        <div
                          className="bg-warning-500 h-1.5 rounded-full transition-all duration-500"
                          style={{ width: `${repo.progress_percent}%` }}
                        />
                      </div>
                      <span className="text-xs text-gray-500 w-8">{repo.progress_percent}%</span>
                    </div>
                  ) : (
                    <div className="flex items-center gap-2">
                      {getRepoStatusIcon(repo.status || 'pending')}
                      {getStatusBadge(repo.status || 'pending')}
                    </div>
                  )}
                </CardBody>
              </Card>
            </motion.div>
          ))}
        </div>
      )}

      {/* Vibe Files Section */}
      <motion.div
        initial={{ opacity: 0, y: 20 }}
        animate={{ opacity: 1, y: 0 }}
        transition={{ delay: 0.2 }}
        className="mt-8"
      >
        <Card>
          <CardHeader>
            <CardTitle className="flex items-center gap-2">
              <FileText className="w-5 h-5 text-primary-500" />
              Context Files
            </CardTitle>
            <div className="flex items-center gap-2">
              {hasVibeFiles && (
                <Button
                  size="sm"
                  variant="ghost"
                  onClick={handleGenerateVibeFiles}
                  disabled={generating || status === 'indexing'}
                >
                  {generating ? (
                    <Loader2 className="w-4 h-4 animate-spin" />
                  ) : (
                    <RefreshCw className="w-4 h-4" />
                  )}
                </Button>
              )}
              {!hasVibeFiles && repos.length > 0 && (
                <Button
                  size="sm"
                  onClick={handleGenerateVibeFiles}
                  disabled={generating || status === 'indexing'}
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
            </div>
          </CardHeader>
          <CardBody className="pt-0 space-y-2">
            {vibeLoading ? (
              <div className="flex items-center justify-center py-8">
                <Loader2 className="w-6 h-6 animate-spin text-gray-400" />
              </div>
            ) : vibeFiles.length === 0 ? (
              <div className="text-center py-6">
                <FileText className="w-8 h-8 text-gray-300 mx-auto mb-2" />
                <p className="text-sm text-gray-500">No context files yet</p>
                {repos.length > 0 ? (
                  <Button
                    size="sm"
                    className="mt-3"
                    onClick={handleGenerateVibeFiles}
                    disabled={generating || status === 'indexing'}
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
                ) : (
                  <p className="text-xs text-gray-400 mt-2">Add and index a repository first</p>
                )}
              </div>
            ) : (
              <div className="grid grid-cols-1 md:grid-cols-3 gap-3">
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
                      'w-10 h-10 rounded-lg flex items-center justify-center',
                      file.exists ? 'bg-success-50' : 'bg-gray-100'
                    )}>
                      <FileText className={cn(
                        'w-5 h-5',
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
                      <Sparkles className="w-4 h-4 text-gray-300" />
                    )}
                  </div>
                ))}
              </div>
            )}
          </CardBody>
        </Card>
      </motion.div>

      {/* Vibe File Editor Modal */}
      <VibeFileEditor
        isOpen={!!editingFile}
        workspaceId={project.id}
        filename={editingFile?.name || ''}
        initialContent={editingFile?.content || ''}
        onClose={() => setEditingFile(null)}
        onSave={handleSaveVibeFile}
        onGenerate={editingFile?.name === 'CLAUDE.md' ? handleGenerateVibeFiles : undefined}
      />
    </motion.div>
  )
}
