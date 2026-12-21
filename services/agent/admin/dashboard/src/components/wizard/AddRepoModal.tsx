import { useState } from 'react'
import { motion, AnimatePresence } from 'framer-motion'
import { X, GitBranch, ArrowRight, Loader2 } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { cn } from '@/lib/utils'

interface AddRepoModalProps {
  isOpen: boolean
  projectName?: string
  onClose: () => void
  onSubmit: (url: string, branch: string) => Promise<void>
}

export function AddRepoModal({ isOpen, projectName, onClose, onSubmit }: AddRepoModalProps) {
  const [url, setUrl] = useState('')
  const [branch, setBranch] = useState('main')
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState<string | null>(null)

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault()
    if (!url.trim()) {
      setError('Repository URL is required')
      return
    }

    setLoading(true)
    setError(null)

    try {
      await onSubmit(url.trim(), branch.trim() || 'main')
      setUrl('')
      setBranch('main')
      onClose()
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to add repository')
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
            onClick={onClose}
          />

          <motion.div
            initial={{ opacity: 0, scale: 0.95, y: 20 }}
            animate={{ opacity: 1, scale: 1, y: 0 }}
            exit={{ opacity: 0, scale: 0.95, y: 20 }}
            transition={{ type: 'spring', damping: 25, stiffness: 300 }}
            className="fixed inset-0 flex items-center justify-center z-50 p-4"
            onClick={e => e.stopPropagation()}
          >
            <div className="bg-white rounded-2xl shadow-2xl w-full max-w-md overflow-hidden">
              {/* Header */}
              <div className="flex items-center justify-between px-6 py-4 border-b border-gray-100">
                <div className="flex items-center gap-3">
                  <div className="w-10 h-10 bg-primary-100 rounded-xl flex items-center justify-center">
                    <GitBranch className="w-5 h-5 text-primary-600" />
                  </div>
                  <div>
                    <h2 className="text-lg font-semibold text-gray-900">Add Repository</h2>
                    {projectName && (
                      <p className="text-sm text-gray-500">to {projectName}</p>
                    )}
                  </div>
                </div>
                <button
                  onClick={onClose}
                  className="w-8 h-8 rounded-lg hover:bg-gray-100 flex items-center justify-center transition-colors"
                >
                  <X className="w-5 h-5 text-gray-400" />
                </button>
              </div>

              {/* Body */}
              <form onSubmit={handleSubmit} className="p-6 space-y-4">
                <label className="block">
                  <span className="text-sm font-medium text-gray-700 mb-1.5 block">
                    Repository URL
                  </span>
                  <input
                    type="text"
                    value={url}
                    onChange={e => setUrl(e.target.value)}
                    placeholder="https://github.com/org/repo.git"
                    className={cn(
                      'w-full px-4 py-3 rounded-xl border bg-gray-50 text-gray-900',
                      'placeholder:text-gray-400 focus:bg-white focus:outline-none focus:ring-2',
                      error
                        ? 'border-error-300 focus:ring-error-500/20 focus:border-error-500'
                        : 'border-gray-200 focus:ring-primary-500/20 focus:border-primary-500'
                    )}
                    autoFocus
                  />
                </label>

                <label className="block">
                  <span className="text-sm font-medium text-gray-700 mb-1.5 block">
                    Branch
                  </span>
                  <input
                    type="text"
                    value={branch}
                    onChange={e => setBranch(e.target.value)}
                    placeholder="main"
                    className={cn(
                      'w-full px-4 py-3 rounded-xl border bg-gray-50 text-gray-900',
                      'placeholder:text-gray-400 focus:bg-white focus:outline-none focus:ring-2',
                      'border-gray-200 focus:ring-primary-500/20 focus:border-primary-500'
                    )}
                  />
                </label>

                {error && (
                  <motion.p
                    initial={{ opacity: 0, y: -5 }}
                    animate={{ opacity: 1, y: 0 }}
                    className="text-sm text-error-500"
                  >
                    {error}
                  </motion.p>
                )}

                <div className="flex items-center gap-3 pt-2">
                  <Button
                    type="button"
                    variant="secondary"
                    className="flex-1"
                    onClick={onClose}
                    disabled={loading}
                  >
                    Cancel
                  </Button>
                  <Button
                    type="submit"
                    className="flex-1"
                    disabled={loading || !url.trim()}
                  >
                    {loading ? (
                      <Loader2 className="w-4 h-4 animate-spin" />
                    ) : (
                      <>
                        Add & Index
                        <ArrowRight className="w-4 h-4" />
                      </>
                    )}
                  </Button>
                </div>
              </form>
            </div>
          </motion.div>
        </>
      )}
    </AnimatePresence>
  )
}
