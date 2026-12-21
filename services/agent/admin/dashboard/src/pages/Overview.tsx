import { useNavigate } from 'react-router-dom'
import { motion } from 'framer-motion'
import { Folder, GitBranch, Rocket, ArrowRight } from 'lucide-react'
import type { Workspace, Project } from '@/lib/api'
import { Button } from '@/components/ui/button'
import { Card, CardBody } from '@/components/ui/card'
import { Badge } from '@/components/ui/badge'

interface OverviewProps {
  workspaces: Record<string, Workspace>
  projects: Record<string, Project>
  onCreateWorkspace: () => void
}

export function Overview({ workspaces, projects, onCreateWorkspace }: OverviewProps) {
  const navigate = useNavigate()
  const wsArray = Object.values(workspaces)
  const projCount = Object.keys(projects).length
  const repoCount = Object.values(projects).reduce(
    (sum, p) => sum + Object.keys(p.repos || {}).length,
    0
  )

  if (wsArray.length === 0) {
    return (
      <motion.div
        initial={{ opacity: 0, y: 20 }}
        animate={{ opacity: 1, y: 0 }}
        className="flex flex-col items-center justify-center min-h-[60vh] text-center px-4"
      >
        <div className="w-20 h-20 bg-gray-100 rounded-2xl flex items-center justify-center mb-6">
          <Rocket className="w-10 h-10 text-gray-400" />
        </div>
        <h1 className="text-2xl font-bold text-gray-900 mb-2">Welcome to SquadCode</h1>
        <p className="text-gray-500 max-w-md mb-8">
          Create your first workspace to start organizing your projects and let AI understand your codebase.
        </p>
        <Button size="lg" onClick={onCreateWorkspace}>
          Create Workspace
        </Button>
      </motion.div>
    )
  }

  return (
    <motion.div
      initial={{ opacity: 0 }}
      animate={{ opacity: 1 }}
      transition={{ duration: 0.3 }}
    >
      {/* Stats */}
      <div className="grid grid-cols-1 md:grid-cols-3 gap-4 mb-8">
        {[
          { label: 'Workspaces', value: wsArray.length, icon: Folder },
          { label: 'Projects', value: projCount, icon: GitBranch },
          { label: 'Repositories', value: repoCount, icon: GitBranch },
        ].map((stat, i) => (
          <motion.div
            key={stat.label}
            initial={{ opacity: 0, y: 20 }}
            animate={{ opacity: 1, y: 0 }}
            transition={{ delay: i * 0.1 }}
          >
            <Card>
              <CardBody>
                <div className="flex items-center justify-between">
                  <div>
                    <p className="text-sm font-medium text-gray-500 mb-1">{stat.label}</p>
                    <p className="text-3xl font-bold text-gray-900">{stat.value}</p>
                  </div>
                  <div className="w-12 h-12 bg-primary-50 rounded-xl flex items-center justify-center">
                    <stat.icon className="w-6 h-6 text-primary-600" />
                  </div>
                </div>
              </CardBody>
            </Card>
          </motion.div>
        ))}
      </div>

      {/* Workspaces List */}
      <div>
        <div className="flex items-center justify-between mb-4">
          <h2 className="text-lg font-semibold text-gray-900">All Workspaces</h2>
        </div>

        <div className="space-y-2">
          {wsArray.map((ws, i) => {
            const wsProjects = Object.values(projects).filter(
              p => (p.workspace_id || 'default') === ws.id
            )
            const repos = wsProjects.reduce(
              (sum, p) => sum + Object.keys(p.repos || {}).length,
              0
            )

            // Use workspace readiness from API
            const readiness = ws.readiness || 0
            const readinessStatus = ws.readiness_status || (readiness >= 100 ? 'ready' : readiness > 0 ? 'partial' : 'pending')

            return (
              <motion.div
                key={ws.id}
                initial={{ opacity: 0, x: -20 }}
                animate={{ opacity: 1, x: 0 }}
                transition={{ delay: i * 0.05 }}
              >
                <Card
                  className="cursor-pointer group"
                  onClick={() => navigate(`/workspace/${ws.id}`)}
                >
                  <CardBody className="flex items-center gap-4">
                    <div className="w-12 h-12 bg-gradient-to-br from-primary-100 to-purple-100 rounded-xl flex items-center justify-center relative">
                      <Folder className="w-6 h-6 text-primary-600" />
                      {/* Readiness ring */}
                      <svg className="absolute inset-0 w-12 h-12 -rotate-90">
                        <circle
                          cx="24" cy="24" r="20"
                          fill="none"
                          stroke="currentColor"
                          strokeWidth="3"
                          className="text-gray-200"
                        />
                        <circle
                          cx="24" cy="24" r="20"
                          fill="none"
                          stroke="currentColor"
                          strokeWidth="3"
                          strokeDasharray={`${readiness * 1.26} 126`}
                          className={readiness >= 100 ? 'text-success-500' : readiness > 0 ? 'text-warning-500' : 'text-gray-300'}
                        />
                      </svg>
                    </div>
                    <div className="flex-1 min-w-0">
                      <h3 className="font-semibold text-gray-900 group-hover:text-primary-600 transition-colors">
                        {ws.name}
                      </h3>
                      <p className="text-sm text-gray-500">
                        {ws.project_count || wsProjects.length} projects · {repos} repos
                      </p>
                    </div>
                    <div className="flex items-center gap-3">
                      <div className="text-right">
                        <p className="text-lg font-bold text-gray-900">{readiness}%</p>
                        <p className="text-xs text-gray-500">ready</p>
                      </div>
                      <Badge variant={readinessStatus === 'ready' ? 'success' : readinessStatus === 'partial' ? 'warning' : 'default'}>
                        {readinessStatus === 'ready' ? 'Ready' : readinessStatus === 'partial' ? 'Partial' : 'Pending'}
                      </Badge>
                    </div>
                    <ArrowRight className="w-5 h-5 text-gray-400 group-hover:text-primary-600 group-hover:translate-x-1 transition-all" />
                  </CardBody>
                </Card>
              </motion.div>
            )
          })}
        </div>
      </div>
    </motion.div>
  )
}
