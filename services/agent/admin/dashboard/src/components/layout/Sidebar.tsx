import { Link, useLocation, useNavigate } from 'react-router-dom'
import { useState } from 'react'
import { motion, AnimatePresence } from 'framer-motion'
import {
  LayoutGrid,
  ChevronRight,
  Plus,
  Folder,
  FolderOpen,
  MessageSquare,
  Users,
  Shield,
  Plug,
  Settings,
  CreditCard
} from 'lucide-react'
import { cn } from '@/lib/utils'
import type { Workspace, Project } from '@/lib/api'
import { Button } from '@/components/ui/button'

interface SidebarProps {
  workspaces: Record<string, Workspace>
  projects: Record<string, Project>
  onCreateWorkspace: () => void
}

export function Sidebar({ workspaces, projects, onCreateWorkspace }: SidebarProps) {
  const location = useLocation()
  const navigate = useNavigate()
  const [expandedWorkspaces, setExpandedWorkspaces] = useState<Set<string>>(new Set())

  const toggleWorkspace = (wid: string) => {
    setExpandedWorkspaces(prev => {
      const next = new Set(prev)
      if (next.has(wid)) next.delete(wid)
      else next.add(wid)
      return next
    })
  }

  const wsArray = Object.values(workspaces)

  return (
    <aside className="w-[280px] bg-white border-r border-gray-200 flex flex-col fixed top-0 left-0 bottom-0 z-50">
      {/* Logo */}
      <div className="h-16 px-5 flex items-center border-b border-gray-200">
        <Link to="/" className="flex items-center gap-3">
          <div className="w-9 h-9 bg-gradient-to-br from-primary-500 to-purple-600 rounded-lg flex items-center justify-center text-white font-bold text-lg shadow-lg shadow-primary-500/25">
            S
          </div>
          <span className="font-bold text-lg tracking-tight text-gray-900">SquadCode</span>
        </Link>
      </div>

      {/* Navigation */}
      <nav className="flex-1 overflow-y-auto p-4">
        {/* Navigation */}
        <div className="mb-6">
          <div className="text-xs font-semibold uppercase tracking-wider text-gray-400 px-3 mb-2">
            Navigation
          </div>
          <div className="space-y-1">
            <Link
              to="/"
              className={cn(
                'flex items-center gap-3 px-3 py-2 rounded-lg font-medium text-sm transition-all duration-150',
                location.pathname === '/'
                  ? 'bg-primary-50 text-primary-600'
                  : 'text-gray-600 hover:bg-gray-100 hover:text-gray-900'
              )}
            >
              <LayoutGrid className="w-5 h-5" />
              <span>Overview</span>
            </Link>
            <Link
              to="/whatsapp"
              className={cn(
                'flex items-center gap-3 px-3 py-2 rounded-lg font-medium text-sm transition-all duration-150',
                location.pathname === '/whatsapp'
                  ? 'bg-primary-50 text-primary-600'
                  : 'text-gray-600 hover:bg-gray-100 hover:text-gray-900'
              )}
            >
              <MessageSquare className="w-5 h-5" />
              <span>WhatsApp</span>
            </Link>
            <Link
              to="/users"
              className={cn(
                'flex items-center gap-3 px-3 py-2 rounded-lg font-medium text-sm transition-all duration-150',
                location.pathname === '/users'
                  ? 'bg-primary-50 text-primary-600'
                  : 'text-gray-600 hover:bg-gray-100 hover:text-gray-900'
              )}
            >
              <Users className="w-5 h-5" />
              <span>Users</span>
            </Link>
            <Link
              to="/access"
              className={cn(
                'flex items-center gap-3 px-3 py-2 rounded-lg font-medium text-sm transition-all duration-150',
                location.pathname === '/access'
                  ? 'bg-primary-50 text-primary-600'
                  : 'text-gray-600 hover:bg-gray-100 hover:text-gray-900'
              )}
            >
              <Shield className="w-5 h-5" />
              <span>Access</span>
            </Link>
          </div>
        </div>

        {/* Account */}
        <div className="mb-6">
          <div className="text-xs font-semibold uppercase tracking-wider text-gray-400 px-3 mb-2">
            Account
          </div>
          <div className="space-y-1">
            <Link
              to="/integrations"
              className={cn(
                'flex items-center gap-3 px-3 py-2 rounded-lg font-medium text-sm transition-all duration-150',
                location.pathname === '/integrations'
                  ? 'bg-primary-50 text-primary-600'
                  : 'text-gray-600 hover:bg-gray-100 hover:text-gray-900'
              )}
            >
              <Plug className="w-5 h-5" />
              <span>Integrations</span>
            </Link>
            <Link
              to="/billing"
              className={cn(
                'flex items-center gap-3 px-3 py-2 rounded-lg font-medium text-sm transition-all duration-150',
                location.pathname === '/billing'
                  ? 'bg-primary-50 text-primary-600'
                  : 'text-gray-600 hover:bg-gray-100 hover:text-gray-900'
              )}
            >
              <CreditCard className="w-5 h-5" />
              <span>Billing</span>
            </Link>
            <Link
              to="/settings"
              className={cn(
                'flex items-center gap-3 px-3 py-2 rounded-lg font-medium text-sm transition-all duration-150',
                location.pathname === '/settings'
                  ? 'bg-primary-50 text-primary-600'
                  : 'text-gray-600 hover:bg-gray-100 hover:text-gray-900'
              )}
            >
              <Settings className="w-5 h-5" />
              <span>Settings</span>
            </Link>
          </div>
        </div>

        {/* Workspaces */}
        <div>
          <div className="text-xs font-semibold uppercase tracking-wider text-gray-400 px-3 mb-2">
            Workspaces
          </div>

          {wsArray.length === 0 ? (
            <div className="px-3 py-2 text-sm text-gray-400">No workspaces yet</div>
          ) : (
            <div className="space-y-1">
              {wsArray.map(ws => {
                const wsProjects = Object.values(projects).filter(
                  p => (p.workspace_id || 'default') === ws.id
                )
                const isExpanded = expandedWorkspaces.has(ws.id)
                const isActive = location.pathname === `/workspace/${ws.id}`

                return (
                  <div key={ws.id}>
                    <div
                      className={cn(
                        'flex items-center gap-2 px-3 py-2 rounded-lg cursor-pointer transition-all duration-150',
                        isActive
                          ? 'bg-primary-50 text-primary-600'
                          : 'text-gray-600 hover:bg-gray-100 hover:text-gray-900'
                      )}
                      onClick={() => {
                        toggleWorkspace(ws.id)
                        navigate(`/workspace/${ws.id}`)
                      }}
                    >
                      <motion.div
                        animate={{ rotate: isExpanded ? 90 : 0 }}
                        transition={{ duration: 0.15 }}
                      >
                        <ChevronRight className="w-4 h-4 text-gray-400" />
                      </motion.div>
                      {isExpanded ? (
                        <FolderOpen className="w-4 h-4" />
                      ) : (
                        <Folder className="w-4 h-4" />
                      )}
                      <span className="flex-1 truncate text-sm font-medium">{ws.name}</span>
                      <div className="w-2 h-2 rounded-full bg-success-500" />
                    </div>

                    <AnimatePresence>
                      {isExpanded && wsProjects.length > 0 && (
                        <motion.div
                          initial={{ height: 0, opacity: 0 }}
                          animate={{ height: 'auto', opacity: 1 }}
                          exit={{ height: 0, opacity: 0 }}
                          transition={{ duration: 0.2 }}
                          className="overflow-hidden"
                        >
                          <div className="pl-9 py-1 space-y-0.5">
                            {wsProjects.map(p => {
                              const isProjActive = location.pathname === `/project/${p.id}`
                              return (
                                <Link
                                  key={p.id}
                                  to={`/project/${p.id}`}
                                  className={cn(
                                    'flex items-center gap-2 px-3 py-1.5 rounded-lg text-sm transition-all duration-150',
                                    isProjActive
                                      ? 'bg-primary-50 text-primary-600'
                                      : 'text-gray-500 hover:bg-gray-100 hover:text-gray-900'
                                  )}
                                >
                                  <div className={cn(
                                    'w-1.5 h-1.5 rounded-full',
                                    Object.keys(p.repos || {}).length > 0 ? 'bg-success-500' : 'bg-gray-300'
                                  )} />
                                  <span className="truncate">{p.name}</span>
                                </Link>
                              )
                            })}
                          </div>
                        </motion.div>
                      )}
                    </AnimatePresence>
                  </div>
                )
              })}
            </div>
          )}
        </div>
      </nav>

      {/* Footer */}
      <div className="p-4 border-t border-gray-200">
        <Button
          variant="primary"
          className="w-full"
          onClick={onCreateWorkspace}
        >
          <Plus className="w-4 h-4" />
          New Workspace
        </Button>
      </div>
    </aside>
  )
}
