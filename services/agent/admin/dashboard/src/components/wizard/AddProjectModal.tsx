import { useState } from 'react'
import { motion, AnimatePresence } from 'framer-motion'
import { X, GitBranch, ArrowRight, Loader2, Plus, Trash2 } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { cn } from '@/lib/utils'

interface RepoInput {
  id: string
  url: string
  branch: string
}

interface AddProjectModalProps {
  isOpen: boolean
  workspaceName?: string
  onClose: () => void
  onSubmit: (name: string, repos: Array<{ url: string; branch: string }>) => Promise<void>
}

export function AddProjectModal({ isOpen, workspaceName, onClose, onSubmit }: AddProjectModalProps) {
  const [step, setStep] = useState<'name' | 'repos'>('name')
  const [name, setName] = useState('')
  const [repos, setRepos] = useState<RepoInput[]>([
    { id: crypto.randomUUID(), url: '', branch: 'main' }
  ])
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState<string | null>(null)

  const reset = () => {
    setStep('name')
    setName('')
    setRepos([{ id: crypto.randomUUID(), url: '', branch: 'main' }])
    setError(null)
  }

  const handleClose = () => {
    reset()
    onClose()
  }

  const handleNameNext = () => {
    if (!name.trim()) {
      setError('Project name is required')
      return
    }
    setError(null)
    setStep('repos')
  }

  const handleAddRepo = () => {
    setRepos([...repos, { id: crypto.randomUUID(), url: '', branch: 'main' }])
  }

  const handleRemoveRepo = (id: string) => {
    if (repos.length > 1) {
      setRepos(repos.filter(r => r.id !== id))
    }
  }

  const handleRepoChange = (id: string, field: 'url' | 'branch', value: string) => {
    setRepos(repos.map(r => r.id === id ? { ...r, [field]: value } : r))
  }

  const handleSubmit = async () => {
    const validRepos = repos.filter(r => r.url.trim())
    if (validRepos.length === 0) {
      setError('At least one repository URL is required')
      return
    }

    setLoading(true)
    setError(null)

    try {
      await onSubmit(
        name.trim(),
        validRepos.map(r => ({ url: r.url.trim(), branch: r.branch.trim() || 'main' }))
      )
      reset()
      onClose()
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to create project')
    } finally {
      setLoading(false)
    }
  }

  return (
    <AnimatePresence>
      {isOpen && (
        <>
          <motion.div
            initial={{ opacity: 0 }}
            animate={{ opacity: 1 }}
            exit={{ opacity: 0 }}
            className="fixed inset-0 bg-black/50 backdrop-blur-sm z-50"
            onClick={handleClose}
          />

          <motion.div
            initial={{ opacity: 0, scale: 0.95, y: 20 }}
            animate={{ opacity: 1, scale: 1, y: 0 }}
            exit={{ opacity: 0, scale: 0.95, y: 20 }}
            transition={{ type: 'spring', damping: 25, stiffness: 300 }}
            className="fixed inset-0 flex items-center justify-center z-50 p-4"
            onClick={e => e.stopPropagation()}
          >
            <div className="bg-white rounded-2xl shadow-2xl w-full max-w-lg overflow-hidden">
              {/* Header */}
              <div className="flex items-center justify-between px-6 py-4 border-b border-gray-100">
                <div className="flex items-center gap-3">
                  <div className="w-10 h-10 bg-primary-100 rounded-xl flex items-center justify-center">
                    <GitBranch className="w-5 h-5 text-primary-600" />
                  </div>
                  <div>
                    <h2 className="text-lg font-semibold text-gray-900">Add Project</h2>
                    {workspaceName && (
                      <p className="text-sm text-gray-500">to {workspaceName}</p>
                    )}
                  </div>
                </div>
                <button
                  onClick={handleClose}
                  className="w-8 h-8 rounded-lg hover:bg-gray-100 flex items-center justify-center transition-colors"
                >
                  <X className="w-5 h-5 text-gray-400" />
                </button>
              </div>

              {/* Step indicator */}
              <div className="px-6 py-3 bg-gray-50 border-b border-gray-100">
                <div className="flex items-center gap-2">
                  <div className={cn(
                    'w-6 h-6 rounded-full flex items-center justify-center text-xs font-medium',
                    step === 'name' ? 'bg-primary-600 text-white' : 'bg-primary-100 text-primary-600'
                  )}>
                    1
                  </div>
                  <div className="flex-1 h-0.5 bg-gray-200">
                    <div className={cn(
                      'h-full bg-primary-600 transition-all duration-300',
                      step === 'repos' ? 'w-full' : 'w-0'
                    )} />
                  </div>
                  <div className={cn(
                    'w-6 h-6 rounded-full flex items-center justify-center text-xs font-medium',
                    step === 'repos' ? 'bg-primary-600 text-white' : 'bg-gray-200 text-gray-500'
                  )}>
                    2
                  </div>
                </div>
                <div className="flex justify-between mt-1.5">
                  <span className="text-xs text-gray-500">Project Name</span>
                  <span className="text-xs text-gray-500">Repositories</span>
                </div>
              </div>

              {/* Body */}
              <div className="p-6">
                <AnimatePresence mode="wait">
                  {step === 'name' ? (
                    <motion.div
                      key="name"
                      initial={{ opacity: 0, x: -20 }}
                      animate={{ opacity: 1, x: 0 }}
                      exit={{ opacity: 0, x: -20 }}
                    >
                      <label className="block mb-4">
                        <span className="text-sm font-medium text-gray-700 mb-1.5 block">
                          Project Name
                        </span>
                        <input
                          type="text"
                          value={name}
                          onChange={e => setName(e.target.value)}
                          placeholder="e.g., Backend Services"
                          className={cn(
                            'w-full px-4 py-3 rounded-xl border bg-gray-50 text-gray-900',
                            'placeholder:text-gray-400 focus:bg-white focus:outline-none focus:ring-2',
                            error
                              ? 'border-error-300 focus:ring-error-500/20 focus:border-error-500'
                              : 'border-gray-200 focus:ring-primary-500/20 focus:border-primary-500'
                          )}
                          autoFocus
                          onKeyDown={e => e.key === 'Enter' && handleNameNext()}
                        />
                        {error && (
                          <motion.p
                            initial={{ opacity: 0, y: -5 }}
                            animate={{ opacity: 1, y: 0 }}
                            className="text-sm text-error-500 mt-1.5"
                          >
                            {error}
                          </motion.p>
                        )}
                      </label>

                      <div className="flex items-center gap-3">
                        <Button
                          type="button"
                          variant="secondary"
                          className="flex-1"
                          onClick={handleClose}
                        >
                          Cancel
                        </Button>
                        <Button
                          type="button"
                          className="flex-1"
                          onClick={handleNameNext}
                        >
                          Next
                          <ArrowRight className="w-4 h-4" />
                        </Button>
                      </div>
                    </motion.div>
                  ) : (
                    <motion.div
                      key="repos"
                      initial={{ opacity: 0, x: 20 }}
                      animate={{ opacity: 1, x: 0 }}
                      exit={{ opacity: 0, x: 20 }}
                    >
                      <div className="space-y-3 mb-4 max-h-[300px] overflow-y-auto">
                        {repos.map((repo) => (
                          <motion.div
                            key={repo.id}
                            initial={{ opacity: 0, y: -10 }}
                            animate={{ opacity: 1, y: 0 }}
                            className="flex items-start gap-2"
                          >
                            <div className="flex-1 space-y-2">
                              <input
                                type="text"
                                value={repo.url}
                                onChange={e => handleRepoChange(repo.id, 'url', e.target.value)}
                                placeholder="https://github.com/org/repo.git"
                                className={cn(
                                  'w-full px-3 py-2 rounded-lg border bg-gray-50 text-gray-900 text-sm',
                                  'placeholder:text-gray-400 focus:bg-white focus:outline-none focus:ring-2',
                                  'border-gray-200 focus:ring-primary-500/20 focus:border-primary-500'
                                )}
                              />
                              <input
                                type="text"
                                value={repo.branch}
                                onChange={e => handleRepoChange(repo.id, 'branch', e.target.value)}
                                placeholder="Branch (default: main)"
                                className={cn(
                                  'w-full px-3 py-2 rounded-lg border bg-gray-50 text-gray-900 text-sm',
                                  'placeholder:text-gray-400 focus:bg-white focus:outline-none focus:ring-2',
                                  'border-gray-200 focus:ring-primary-500/20 focus:border-primary-500'
                                )}
                              />
                            </div>
                            <button
                              type="button"
                              onClick={() => handleRemoveRepo(repo.id)}
                              disabled={repos.length === 1}
                              className={cn(
                                'w-8 h-8 rounded-lg flex items-center justify-center mt-1',
                                repos.length === 1
                                  ? 'text-gray-300 cursor-not-allowed'
                                  : 'text-gray-400 hover:bg-gray-100 hover:text-error-500'
                              )}
                            >
                              <Trash2 className="w-4 h-4" />
                            </button>
                          </motion.div>
                        ))}
                      </div>

                      <button
                        type="button"
                        onClick={handleAddRepo}
                        className="w-full py-2 border-2 border-dashed border-gray-200 rounded-xl text-sm text-gray-500 hover:border-primary-300 hover:text-primary-600 transition-colors flex items-center justify-center gap-2 mb-4"
                      >
                        <Plus className="w-4 h-4" />
                        Add another repository
                      </button>

                      {error && (
                        <motion.p
                          initial={{ opacity: 0, y: -5 }}
                          animate={{ opacity: 1, y: 0 }}
                          className="text-sm text-error-500 mb-4"
                        >
                          {error}
                        </motion.p>
                      )}

                      <div className="flex items-center gap-3">
                        <Button
                          type="button"
                          variant="secondary"
                          className="flex-1"
                          onClick={() => setStep('name')}
                          disabled={loading}
                        >
                          Back
                        </Button>
                        <Button
                          type="button"
                          className="flex-1"
                          onClick={handleSubmit}
                          disabled={loading}
                        >
                          {loading ? (
                            <Loader2 className="w-4 h-4 animate-spin" />
                          ) : (
                            <>
                              Create & Index
                              <ArrowRight className="w-4 h-4" />
                            </>
                          )}
                        </Button>
                      </div>
                    </motion.div>
                  )}
                </AnimatePresence>
              </div>
            </div>
          </motion.div>
        </>
      )}
    </AnimatePresence>
  )
}
