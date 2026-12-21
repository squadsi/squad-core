import { useState, useEffect, useCallback } from 'react'
import { BrowserRouter, Routes, Route } from 'react-router-dom'
import { Sidebar } from '@/components/layout/Sidebar'
import { LiveBanner } from '@/components/LiveBanner'
import { CreateWorkspaceModal } from '@/components/wizard/CreateWorkspaceModal'
import { AddProjectModal } from '@/components/wizard/AddProjectModal'
import { AddRepoModal } from '@/components/wizard/AddRepoModal'
import { Overview } from '@/pages/Overview'
import { WorkspacePage } from '@/pages/Workspace'
import { ProjectPage } from '@/pages/Project'
import { WhatsAppPage } from '@/pages/WhatsApp'
import { UsersPage } from '@/pages/Users'
import { AccessPage } from '@/pages/Access'
import { IntegrationsPage } from '@/pages/Integrations'
import { SettingsPage } from '@/pages/Settings'
import { BillingPage } from '@/pages/Billing'
import type { Workspace, Project, Repo } from '@/lib/api'
import {
  fetchWorkspaces,
  fetchProjects,
  createWorkspace,
  setupWorkspace
} from '@/lib/api'

export default function App() {
  const [workspaces, setWorkspaces] = useState<Record<string, Workspace>>({})
  const [projects, setProjects] = useState<Record<string, Project>>({})
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)

  // Modal states
  const [showCreateWorkspace, setShowCreateWorkspace] = useState(false)
  const [showAddProject, setShowAddProject] = useState<string | null>(null) // workspace id
  const [showAddRepo, setShowAddRepo] = useState<string | null>(null) // project id

  // Banner state
  const [banner, setBanner] = useState<{
    show: boolean
    type: 'indexing' | 'success' | 'error'
    message: string
    progress?: number
    subMessage?: string
  }>({ show: false, type: 'indexing', message: '' })

  // Load data
  const loadData = useCallback(async () => {
    try {
      const [ws, proj] = await Promise.all([
        fetchWorkspaces(),
        fetchProjects()
      ])
      setWorkspaces(ws)
      setProjects(proj)
      setError(null)
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to load data')
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    loadData()
    const interval = setInterval(loadData, 30000)
    return () => clearInterval(interval)
  }, []) // eslint-disable-line react-hooks/exhaustive-deps

  // Check if any project is indexing
  useEffect(() => {
    const indexingProject = Object.values(projects).find(p => p.status === 'indexing')
    if (indexingProject) {
      setBanner({
        show: true,
        type: 'indexing',
        message: `Indexing ${indexingProject.name}`,
        progress: indexingProject.progress_percent,
        subMessage: indexingProject.current_operation
      })
    } else if (banner.type === 'indexing' && banner.show) {
      // Was indexing, now complete
      setBanner({
        show: true,
        type: 'success',
        message: 'Indexing complete!'
      })
      setTimeout(() => setBanner(b => ({ ...b, show: false })), 3000)
    }
  }, [projects])

  // Handlers
  const handleCreateWorkspace = async (name: string) => {
    const ws = await createWorkspace(name)
    setWorkspaces(prev => ({ ...prev, [ws.id]: ws }))
  }

  const handleAddProject = async (
    name: string,
    repos: Array<{ url: string; branch: string }>
  ) => {
    const workspaceId = showAddProject
    if (!workspaceId) return

    // Call setup endpoint which creates project and starts indexing
    await setupWorkspace(workspaceId, name, repos)
    await loadData() // Refresh to get new project
  }

  const handleAddRepo = async (url: string, branch: string) => {
    const projectId = showAddRepo
    if (!projectId) return

    // For now, we'd need to call an add-repo endpoint
    // This is a simplified version
    console.log('Add repo:', projectId, url, branch)
    await loadData()
  }

  const handleDeleteWorkspace = async (id: string) => {
    // Call delete endpoint
    console.log('Delete workspace:', id)
    setWorkspaces(prev => {
      const next = { ...prev }
      delete next[id]
      return next
    })
  }

  const handleDeleteProject = async (id: string) => {
    // Call delete endpoint
    console.log('Delete project:', id)
    setProjects(prev => {
      const next = { ...prev }
      delete next[id]
      return next
    })
  }

  const handleReindex = async (projectId: string) => {
    const project = projects[projectId]
    if (!project) return

    // Re-index by calling setup with existing repos
    const repos = (Object.entries(project.repos || {}) as [string, Repo][]).map(([, repo]) => ({
      url: repo.url || '',
      branch: repo.branch || 'main'
    })).filter(r => r.url)

    if (repos.length > 0) {
      await setupWorkspace(project.workspace_id || 'default', project.name, repos)
      await loadData()
    }
  }

  if (loading) {
    return (
      <div className="min-h-screen bg-gray-50 flex items-center justify-center">
        <div className="w-8 h-8 border-4 border-primary-600 border-t-transparent rounded-full animate-spin" />
      </div>
    )
  }

  return (
    <BrowserRouter basename="/app">
      <div className="min-h-screen bg-gray-50">
        <LiveBanner {...banner} />

        <div className="flex">
          <Sidebar
            workspaces={workspaces}
            projects={projects}
            onCreateWorkspace={() => setShowCreateWorkspace(true)}
          />

          <main className="flex-1 ml-[280px] p-8">
            <div className="max-w-6xl mx-auto">
              {error && (
                <div className="mb-6 p-4 bg-error-50 border border-error-200 rounded-xl text-error-700">
                  {error}
                </div>
              )}

              <Routes>
                <Route
                  path="/"
                  element={
                    <Overview
                      workspaces={workspaces}
                      projects={projects}
                      onCreateWorkspace={() => setShowCreateWorkspace(true)}
                    />
                  }
                />
                <Route
                  path="/workspace/:id"
                  element={
                    <WorkspacePage
                      workspaces={workspaces}
                      projects={projects}
                      onAddProject={wsId => setShowAddProject(wsId)}
                      onDeleteWorkspace={handleDeleteWorkspace}
                    />
                  }
                />
                <Route
                  path="/project/:id"
                  element={
                    <ProjectPage
                      workspaces={workspaces}
                      projects={projects}
                      onAddRepo={projId => setShowAddRepo(projId)}
                      onReindex={handleReindex}
                      onDeleteProject={handleDeleteProject}
                    />
                  }
                />
                <Route path="/whatsapp" element={<WhatsAppPage />} />
                <Route path="/users" element={<UsersPage />} />
                <Route path="/access" element={<AccessPage />} />
                <Route path="/integrations" element={<IntegrationsPage />} />
                <Route path="/billing" element={<BillingPage />} />
                <Route path="/settings" element={<SettingsPage />} />
              </Routes>
            </div>
          </main>
        </div>

        {/* Modals */}
        <CreateWorkspaceModal
          isOpen={showCreateWorkspace}
          onClose={() => setShowCreateWorkspace(false)}
          onSubmit={handleCreateWorkspace}
        />

        <AddProjectModal
          isOpen={!!showAddProject}
          workspaceName={showAddProject ? workspaces[showAddProject]?.name : undefined}
          onClose={() => setShowAddProject(null)}
          onSubmit={handleAddProject}
        />

        <AddRepoModal
          isOpen={!!showAddRepo}
          projectName={showAddRepo ? projects[showAddRepo]?.name : undefined}
          onClose={() => setShowAddRepo(null)}
          onSubmit={handleAddRepo}
        />
      </div>
    </BrowserRouter>
  )
}
