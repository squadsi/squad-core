import { useState, useEffect, useCallback } from 'react'
import { motion } from 'framer-motion'
import {
  Shield,
  Plus,
  RefreshCw,
  Loader2,
  Phone,
  Folder
} from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Card, CardBody } from '@/components/ui/card'
import { Badge } from '@/components/ui/badge'
import {
  fetchMemberships,
  fetchProjects,
  assignRole,
  type Membership,
  type Project
} from '@/lib/api'

export function AccessPage() {
  const [memberships, setMemberships] = useState<Record<string, Membership>>({})
  const [projects, setProjects] = useState<Record<string, Project>>({})
  const [loading, setLoading] = useState(true)
  const [showAssignModal, setShowAssignModal] = useState(false)
  const [assignPhone, setAssignPhone] = useState('')
  const [assignProject, setAssignProject] = useState('')
  const [assignRoleValue, setAssignRoleValue] = useState('developer')
  const [submitting, setSubmitting] = useState(false)

  const loadData = useCallback(async () => {
    try {
      const [m, p] = await Promise.all([fetchMemberships(), fetchProjects()])
      setMemberships(m)
      setProjects(p)
    } catch (err) {
      console.error('Failed to load data:', err)
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    loadData()
  }, [loadData])

  const handleAssign = async () => {
    if (!assignPhone || !assignProject) return
    setSubmitting(true)
    try {
      await assignRole(assignPhone, assignProject, assignRoleValue)
      setShowAssignModal(false)
      setAssignPhone('')
      setAssignProject('')
      setAssignRoleValue('developer')
      loadData()
    } catch (err) {
      console.error('Failed to assign role:', err)
    } finally {
      setSubmitting(false)
    }
  }

  const getRoleBadgeVariant = (role: string) => {
    switch (role) {
      case 'owner': return 'success'
      case 'admin': return 'default'
      case 'developer': return 'default'
      case 'reviewer': return 'warning'
      case 'support': return 'default'
      default: return 'default'
    }
  }

  // Flatten memberships into rows
  const rows: Array<{ phone: string; projectId: string; projectName: string; role: string }> = []
  Object.entries(memberships).forEach(([phone, membership]) => {
    Object.entries(membership.projects || {}).forEach(([projectId, role]) => {
      rows.push({
        phone,
        projectId,
        projectName: projects[projectId]?.name || projectId,
        role
      })
    })
  })

  const projectList = Object.entries(projects)

  if (loading) {
    return (
      <div className="flex items-center justify-center min-h-[60vh]">
        <Loader2 className="w-8 h-8 animate-spin text-gray-400" />
      </div>
    )
  }

  return (
    <motion.div
      initial={{ opacity: 0 }}
      animate={{ opacity: 1 }}
      transition={{ duration: 0.3 }}
    >
      <div className="flex items-center justify-between mb-8">
        <div>
          <h1 className="text-2xl font-bold text-gray-900">Access Control</h1>
          <p className="text-gray-500 mt-1">Manage user roles and project permissions</p>
        </div>
        <div className="flex gap-2">
          <Button variant="secondary" size="sm" onClick={loadData}>
            <RefreshCw className="w-4 h-4" />
            Refresh
          </Button>
          <Button onClick={() => setShowAssignModal(true)}>
            <Plus className="w-4 h-4" />
            Assign Role
          </Button>
        </div>
      </div>

      <Card>
        {rows.length === 0 ? (
          <CardBody className="text-center py-12">
            <div className="w-16 h-16 bg-gray-100 rounded-2xl flex items-center justify-center mx-auto mb-4">
              <Shield className="w-8 h-8 text-gray-400" />
            </div>
            <h3 className="text-lg font-semibold text-gray-900 mb-2">No access rules yet</h3>
            <p className="text-gray-500 mb-6">Assign roles to users for specific projects</p>
            <Button onClick={() => setShowAssignModal(true)}>
              <Plus className="w-4 h-4" />
              Assign Role
            </Button>
          </CardBody>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full">
              <thead>
                <tr className="bg-gray-50 border-b border-gray-200">
                  <th className="text-left px-6 py-3 text-xs font-semibold text-gray-500 uppercase tracking-wider">Phone</th>
                  <th className="text-left px-6 py-3 text-xs font-semibold text-gray-500 uppercase tracking-wider">Project</th>
                  <th className="text-left px-6 py-3 text-xs font-semibold text-gray-500 uppercase tracking-wider">Role</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-gray-200">
                {rows.map((row, i) => (
                  <motion.tr
                    key={`${row.phone}-${row.projectId}`}
                    initial={{ opacity: 0, y: 10 }}
                    animate={{ opacity: 1, y: 0 }}
                    transition={{ delay: i * 0.05 }}
                    className="hover:bg-gray-50"
                  >
                    <td className="px-6 py-4">
                      <span className="font-mono text-sm text-gray-600">+{row.phone}</span>
                    </td>
                    <td className="px-6 py-4">
                      <span className="font-medium text-gray-900">{row.projectName}</span>
                    </td>
                    <td className="px-6 py-4">
                      <Badge variant={getRoleBadgeVariant(row.role)}>
                        {row.role}
                      </Badge>
                    </td>
                  </motion.tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Card>

      {/* Assign Role Modal */}
      {showAssignModal && (
        <div className="fixed inset-0 bg-black/50 flex items-center justify-center z-50" onClick={() => setShowAssignModal(false)}>
          <motion.div
            initial={{ opacity: 0, scale: 0.95 }}
            animate={{ opacity: 1, scale: 1 }}
            className="bg-white rounded-2xl shadow-xl w-full max-w-md mx-4 p-6"
            onClick={e => e.stopPropagation()}
          >
            <h3 className="text-lg font-bold text-gray-900 mb-6">Assign Role</h3>

            <div className="space-y-4">
              <div>
                <label className="block text-sm font-medium text-gray-700 mb-1">
                  Phone
                </label>
                <div className="relative">
                  <Phone className="absolute left-3 top-1/2 -translate-y-1/2 w-4 h-4 text-gray-400" />
                  <input
                    type="tel"
                    value={assignPhone}
                    onChange={e => setAssignPhone(e.target.value)}
                    placeholder="9055001234"
                    className="w-full pl-10 pr-4 py-2 border border-gray-200 rounded-lg text-sm focus:outline-none focus:ring-2 focus:ring-primary-500 focus:border-transparent"
                  />
                </div>
              </div>

              <div>
                <label className="block text-sm font-medium text-gray-700 mb-1">
                  Project
                </label>
                <div className="relative">
                  <Folder className="absolute left-3 top-1/2 -translate-y-1/2 w-4 h-4 text-gray-400" />
                  <select
                    value={assignProject}
                    onChange={e => setAssignProject(e.target.value)}
                    className="w-full pl-10 pr-4 py-2 border border-gray-200 rounded-lg text-sm focus:outline-none focus:ring-2 focus:ring-primary-500 focus:border-transparent appearance-none bg-white"
                  >
                    <option value="">Select project...</option>
                    {projectList.map(([id, p]) => (
                      <option key={id} value={id}>{p.name || id}</option>
                    ))}
                  </select>
                </div>
              </div>

              <div>
                <label className="block text-sm font-medium text-gray-700 mb-1">
                  Role
                </label>
                <select
                  value={assignRoleValue}
                  onChange={e => setAssignRoleValue(e.target.value)}
                  className="w-full px-4 py-2 border border-gray-200 rounded-lg text-sm focus:outline-none focus:ring-2 focus:ring-primary-500 focus:border-transparent appearance-none bg-white"
                >
                  <option value="owner">owner — full permissions</option>
                  <option value="admin">admin — approves and manages users</option>
                  <option value="developer">developer — requests fixes and creates PRs</option>
                  <option value="reviewer">reviewer — approves or rejects only</option>
                  <option value="support">support — read and search only</option>
                  <option value="viewer">viewer — view only</option>
                </select>
              </div>
            </div>

            <div className="flex justify-end gap-2 mt-6 pt-4 border-t border-gray-200">
              <Button variant="secondary" onClick={() => setShowAssignModal(false)}>
                Cancel
              </Button>
              <Button onClick={handleAssign} disabled={submitting || !assignPhone || !assignProject}>
                {submitting ? <Loader2 className="w-4 h-4 animate-spin" /> : null}
                Assign
              </Button>
            </div>
          </motion.div>
        </div>
      )}
    </motion.div>
  )
}
