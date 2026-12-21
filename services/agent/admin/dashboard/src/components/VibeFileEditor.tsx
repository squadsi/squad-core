import { useState, useEffect } from 'react'
import { motion, AnimatePresence } from 'framer-motion'
import { X, Save, Loader2, FileText, Sparkles } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { cn } from '@/lib/utils'

interface VibeFileEditorProps {
  isOpen: boolean
  workspaceId: string
  filename: string
  initialContent: string
  onClose: () => void
  onSave: (content: string) => Promise<void>
  onGenerate?: () => Promise<string>
}

export function VibeFileEditor({
  isOpen,
  workspaceId,
  filename,
  initialContent,
  onClose,
  onSave,
  onGenerate
}: VibeFileEditorProps) {
  const [content, setContent] = useState(initialContent)
  const [saving, setSaving] = useState(false)
  const [generating, setGenerating] = useState(false)
  const [dirty, setDirty] = useState(false)

  useEffect(() => {
    setContent(initialContent)
    setDirty(false)
  }, [initialContent, isOpen])

  const handleSave = async () => {
    setSaving(true)
    try {
      await onSave(content)
      setDirty(false)
      onClose()
    } catch (e) {
      console.error('Save failed:', e)
    } finally {
      setSaving(false)
    }
  }

  const handleGenerate = async () => {
    if (!onGenerate) return
    setGenerating(true)
    try {
      const generated = await onGenerate()
      setContent(generated)
      setDirty(true)
    } catch (e) {
      console.error('Generate failed:', e)
    } finally {
      setGenerating(false)
    }
  }

  const handleClose = () => {
    if (dirty && !confirm('You have unsaved changes. Discard them?')) {
      return
    }
    onClose()
  }

  return (
    <AnimatePresence>
      {isOpen && (
        <>
          {/* Backdrop */}
          <motion.div
            initial={{ opacity: 0 }}
            animate={{ opacity: 1 }}
            exit={{ opacity: 0 }}
            className="fixed inset-0 bg-black/50 backdrop-blur-sm z-50"
            onClick={handleClose}
          />

          {/* Modal */}
          <motion.div
            initial={{ opacity: 0, scale: 0.95, y: 20 }}
            animate={{ opacity: 1, scale: 1, y: 0 }}
            exit={{ opacity: 0, scale: 0.95, y: 20 }}
            transition={{ type: 'spring', damping: 25, stiffness: 300 }}
            className="fixed inset-4 md:inset-10 flex items-center justify-center z-50"
            onClick={e => e.stopPropagation()}
          >
            <div className="bg-white rounded-2xl shadow-2xl w-full h-full max-w-4xl max-h-[90vh] flex flex-col overflow-hidden">
              {/* Header */}
              <div className="flex items-center justify-between px-6 py-4 border-b border-gray-100 flex-shrink-0">
                <div className="flex items-center gap-3">
                  <div className="w-10 h-10 bg-primary-100 rounded-xl flex items-center justify-center">
                    <FileText className="w-5 h-5 text-primary-600" />
                  </div>
                  <div>
                    <h2 className="text-lg font-semibold text-gray-900">{filename}</h2>
                    <p className="text-sm text-gray-500">
                      {workspaceId} {dirty && <span className="text-warning-500">· Unsaved changes</span>}
                    </p>
                  </div>
                </div>
                <div className="flex items-center gap-2">
                  {onGenerate && (
                    <Button
                      variant="secondary"
                      size="sm"
                      onClick={handleGenerate}
                      disabled={generating || saving}
                    >
                      {generating ? (
                        <Loader2 className="w-4 h-4 animate-spin" />
                      ) : (
                        <>
                          <Sparkles className="w-4 h-4" />
                          Regenerate
                        </>
                      )}
                    </Button>
                  )}
                  <Button
                    size="sm"
                    onClick={handleSave}
                    disabled={saving || !dirty}
                  >
                    {saving ? (
                      <Loader2 className="w-4 h-4 animate-spin" />
                    ) : (
                      <>
                        <Save className="w-4 h-4" />
                        Save
                      </>
                    )}
                  </Button>
                  <button
                    onClick={handleClose}
                    className="w-8 h-8 rounded-lg hover:bg-gray-100 flex items-center justify-center transition-colors"
                  >
                    <X className="w-5 h-5 text-gray-400" />
                  </button>
                </div>
              </div>

              {/* Editor */}
              <div className="flex-1 overflow-hidden p-4">
                <textarea
                  value={content}
                  onChange={e => {
                    setContent(e.target.value)
                    setDirty(true)
                  }}
                  className={cn(
                    'w-full h-full resize-none rounded-xl border border-gray-200 p-4',
                    'font-mono text-sm text-gray-900 leading-relaxed',
                    'focus:outline-none focus:ring-2 focus:ring-primary-500/20 focus:border-primary-500',
                    'bg-gray-50'
                  )}
                  placeholder={`# ${filename}\n\nStart writing your ${filename} content here...`}
                  spellCheck={false}
                />
              </div>

              {/* Footer */}
              <div className="flex items-center justify-between px-6 py-3 border-t border-gray-100 bg-gray-50 flex-shrink-0">
                <p className="text-xs text-gray-500">
                  {content.length.toLocaleString()} characters
                </p>
                <div className="flex items-center gap-2">
                  <Button variant="secondary" size="sm" onClick={handleClose}>
                    Cancel
                  </Button>
                  <Button size="sm" onClick={handleSave} disabled={saving || !dirty}>
                    {saving ? (
                      <Loader2 className="w-4 h-4 animate-spin" />
                    ) : (
                      <>
                        <Save className="w-4 h-4" />
                        Save Changes
                      </>
                    )}
                  </Button>
                </div>
              </div>
            </div>
          </motion.div>
        </>
      )}
    </AnimatePresence>
  )
}
