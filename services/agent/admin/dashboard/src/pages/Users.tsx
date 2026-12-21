import { useState, useEffect, useCallback } from 'react'
import { motion } from 'framer-motion'
import {
  Users as UsersIcon,
  Plus,
  Trash2,
  RefreshCw,
  Loader2,
  Phone,
  User,
  Mail,
  MessageCircle,
  Hash
} from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Card, CardHeader, CardTitle, CardBody } from '@/components/ui/card'
import { Badge } from '@/components/ui/badge'
import { cn } from '@/lib/utils'
import { fetchUsers, addUser, deleteUser, fetchWorkspaces, type UserInfo, type Workspace } from '@/lib/api'

export function UsersPage() {
  const [users, setUsers] = useState<Record<string, UserInfo>>({})
  const [loading, setLoading] = useState(true)
  const [showAddModal, setShowAddModal] = useState(false)
  const [newUserId, setNewUserId] = useState('')
  const [newUserName, setNewUserName] = useState('')
  const [newUserRole, setNewUserRole] = useState('developer')
  const [newUserIdType, setNewUserIdType] = useState('phone')
  const [newUserWorkspace, setNewUserWorkspace] = useState('')
  const [workspaces, setWorkspaces] = useState<Record<string, Workspace>>({})
  const [submitting, setSubmitting] = useState(false)

  const ID_TYPES = [
    { value: 'phone', label: 'Phone (WhatsApp)', placeholder: '9055001234', icon: Phone },
    { value: 'email', label: 'Email', placeholder: 'user@example.com', icon: Mail },
    { value: 'telegram', label: 'Telegram ID', placeholder: '123456789', icon: MessageCircle },
    { value: 'discord', label: 'Discord ID', placeholder: '123456789012345678', icon: Hash },
    { value: 'slack', label: 'Slack ID', placeholder: 'U0123456789', icon: Hash },
  ]

  const ROLES = [
    { value: 'owner', label: 'Owner', desc: 'Full permissions' },
    { value: 'admin', label: 'Admin', desc: 'Approves and manages users' },
    { value: 'developer', label: 'Developer', desc: 'Requests fixes and creates PRs' },
    { value: 'reviewer', label: 'Reviewer', desc: 'Approves or rejects changes' },
    { value: 'support', label: 'Support', desc: 'Reports issues' },
    { value: 'viewer', label: 'Viewer', desc: 'View only' },
  ]

  const currentIdType = ID_TYPES.find(t => t.value === newUserIdType) || ID_TYPES[0]

  const loadUsers = useCallback(async () => {
    try {
      const userData = await fetchUsers()
      setUsers(userData)
    } catch (err) {
      console.error('Failed to load users:', err)
    }
    try {
      const wsData = await fetchWorkspaces()
      setWorkspaces(wsData)
    } catch (err) {
      console.error('Failed to load workspaces:', err)
    }
    setLoading(false)
  }, [])

  useEffect(() => {
    loadUsers()
  }, [loadUsers])

  const handleAddUser = async () => {
    if (!newUserId || !newUserName) return
    setSubmitting(true)
    try {
      await addUser(newUserId, newUserName, newUserRole, newUserIdType, newUserWorkspace || undefined)
      setShowAddModal(false)
      setNewUserId('')
      setNewUserName('')
      setNewUserRole('developer')
      setNewUserIdType('phone')
      setNewUserWorkspace('')
      loadUsers()
    } catch (err) {
      console.error('Failed to add user:', err)
    } finally {
      setSubmitting(false)
    }
  }

  const handleDeleteUser = async (phone: string) => {
    if (!confirm(`Remove user +${phone}?`)) return
    try {
      await deleteUser(phone)
      // Small delay to let cache invalidation propagate, then reload
      await new Promise(r => setTimeout(r, 300))
      await loadUsers()
    } catch (err) {
      console.error('Failed to delete user:', err)
      alert(`Failed to remove user: ${err instanceof Error ? err.message : 'Unknown error'}`)
    }
  }

  const getRoleBadgeVariant = (role: string) => {
    switch (role) {
      case 'admin': return 'default'
      case 'developer': return 'default'
      case 'owner': return 'success'
      case 'reviewer': return 'warning'
      case 'support': return 'default'
      default: return 'default'
    }
  }

  const userList = Object.entries(users)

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
          <h1 className="text-2xl font-bold text-gray-900">Users</h1>
          <p className="text-gray-500 mt-1">Manage users who can interact with SquadCode</p>
        </div>
        <div className="flex gap-2">
          <Button variant="secondary" size="sm" onClick={loadUsers}>
            <RefreshCw className="w-4 h-4" />
            Refresh
          </Button>
          <Button onClick={() => setShowAddModal(true)}>
            <Plus className="w-4 h-4" />
            Add User
          </Button>
        </div>
      </div>

      <Card>
        {userList.length === 0 ? (
          <CardBody className="text-center py-12">
            <div className="w-16 h-16 bg-gray-100 rounded-2xl flex items-center justify-center mx-auto mb-4">
              <UsersIcon className="w-8 h-8 text-gray-400" />
            </div>
            <h3 className="text-lg font-semibold text-gray-900 mb-2">No users yet</h3>
            <p className="text-gray-500 mb-6">Add users to allow them to interact with SquadCode via WhatsApp, Telegram, Slack, or Discord</p>
            <Button onClick={() => setShowAddModal(true)}>
              <Plus className="w-4 h-4" />
              Add User
            </Button>
          </CardBody>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full">
              <thead>
                <tr className="bg-gray-50 border-b border-gray-200">
                  <th className="text-left px-6 py-3 text-xs font-semibold text-gray-500 uppercase tracking-wider">Identifier</th>
                  <th className="text-left px-6 py-3 text-xs font-semibold text-gray-500 uppercase tracking-wider">Name</th>
                  <th className="text-left px-6 py-3 text-xs font-semibold text-gray-500 uppercase tracking-wider">Role</th>
                  <th className="text-right px-6 py-3 text-xs font-semibold text-gray-500 uppercase tracking-wider">Actions</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-gray-200">
                {userList.map(([id, user], i) => {
                  const idType = user.id_type || 'phone'
                  const IdIcon = idType === 'email' ? Mail : idType === 'telegram' ? MessageCircle : idType === 'discord' || idType === 'slack' ? Hash : Phone
                  const displayId = idType === 'phone' ? `+${id}` : id
                  return (
                  <motion.tr
                    key={id}
                    initial={{ opacity: 0, y: 10 }}
                    animate={{ opacity: 1, y: 0 }}
                    transition={{ delay: i * 0.05 }}
                    className="hover:bg-gray-50"
                  >
                    <td className="px-6 py-4">
                      <div className="flex items-center gap-2">
                        <IdIcon className="w-4 h-4 text-gray-400" />
                        <span className="font-mono text-sm text-gray-600">{displayId}</span>
                      </div>
                    </td>
                    <td className="px-6 py-4">
                      <span className="font-medium text-gray-900">{user.name || '—'}</span>
                    </td>
                    <td className="px-6 py-4">
                      <Badge variant={getRoleBadgeVariant(user.role || 'viewer')}>
                        {user.role || 'viewer'}
                      </Badge>
                    </td>
                    <td className="px-6 py-4 text-right">
                      <Button
                        variant="ghost"
                        size="sm"
                        onClick={() => handleDeleteUser(id)}
                        className="text-error-600 hover:bg-error-50"
                      >
                        <Trash2 className="w-4 h-4" />
                      </Button>
                    </td>
                  </motion.tr>
                  )
                })}
              </tbody>
            </table>
          </div>
        )}
      </Card>

      {/* Add User Modal */}
      {showAddModal && (
        <div className="fixed inset-0 bg-black/50 flex items-center justify-center z-50" onClick={() => setShowAddModal(false)}>
          <motion.div
            initial={{ opacity: 0, scale: 0.95 }}
            animate={{ opacity: 1, scale: 1 }}
            className="bg-white rounded-2xl shadow-xl w-full max-w-md mx-4 p-6"
            onClick={e => e.stopPropagation()}
          >
            <h3 className="text-lg font-bold text-gray-900 mb-6">Add User</h3>

            <div className="space-y-4">
              <div>
                <label className="block text-sm font-medium text-gray-700 mb-1">
                  Identifier Type
                </label>
                <select
                  value={newUserIdType}
                  onChange={e => setNewUserIdType(e.target.value)}
                  className="w-full px-4 py-2 border border-gray-200 rounded-lg text-sm focus:outline-none focus:ring-2 focus:ring-primary-500 focus:border-transparent bg-white"
                >
                  {ID_TYPES.map(type => (
                    <option key={type.value} value={type.value}>
                      {type.label}
                    </option>
                  ))}
                </select>
              </div>

              <div>
                <label className="block text-sm font-medium text-gray-700 mb-1">
                  {currentIdType.label}
                </label>
                <div className="relative">
                  <currentIdType.icon className="absolute left-3 top-1/2 -translate-y-1/2 w-4 h-4 text-gray-400" />
                  <input
                    type={newUserIdType === 'email' ? 'email' : 'text'}
                    value={newUserId}
                    onChange={e => setNewUserId(e.target.value)}
                    placeholder={currentIdType.placeholder}
                    className="w-full pl-10 pr-4 py-2 border border-gray-200 rounded-lg text-sm focus:outline-none focus:ring-2 focus:ring-primary-500 focus:border-transparent"
                  />
                </div>
              </div>

              <div>
                <label className="block text-sm font-medium text-gray-700 mb-1">
                  Name
                </label>
                <div className="relative">
                  <User className="absolute left-3 top-1/2 -translate-y-1/2 w-4 h-4 text-gray-400" />
                  <input
                    type="text"
                    value={newUserName}
                    onChange={e => setNewUserName(e.target.value)}
                    placeholder="Ahmed"
                    className="w-full pl-10 pr-4 py-2 border border-gray-200 rounded-lg text-sm focus:outline-none focus:ring-2 focus:ring-primary-500 focus:border-transparent"
                  />
                </div>
              </div>

              <div>
                <label className="block text-sm font-medium text-gray-700 mb-1">
                  Role
                </label>
                <select
                  value={newUserRole}
                  onChange={e => setNewUserRole(e.target.value)}
                  className="w-full px-4 py-2 border border-gray-200 rounded-lg text-sm focus:outline-none focus:ring-2 focus:ring-primary-500 focus:border-transparent bg-white"
                >
                  {ROLES.map(role => (
                    <option key={role.value} value={role.value}>
                      {role.label} — {role.desc}
                    </option>
                  ))}
                </select>
              </div>

              <div>
                <label className="block text-sm font-medium text-gray-700 mb-1">
                  Workspace
                </label>
                <select
                  value={newUserWorkspace}
                  onChange={e => setNewUserWorkspace(e.target.value)}
                  className="w-full px-4 py-2 border border-gray-200 rounded-lg text-sm focus:outline-none focus:ring-2 focus:ring-primary-500 focus:border-transparent bg-white"
                >
                  <option value="">No workspace</option>
                  {Object.entries(workspaces).map(([wid, ws]) => (
                    <option key={wid} value={wid}>
                      {ws.name || wid}
                    </option>
                  ))}
                </select>
              </div>
            </div>

            <div className="flex justify-end gap-2 mt-6 pt-4 border-t border-gray-200">
              <Button variant="secondary" onClick={() => setShowAddModal(false)}>
                Cancel
              </Button>
              <Button onClick={handleAddUser} disabled={submitting || !newUserId || !newUserName}>
                {submitting ? <Loader2 className="w-4 h-4 animate-spin" /> : null}
                Add User
              </Button>
            </div>
          </motion.div>
        </div>
      )}
    </motion.div>
  )
}
