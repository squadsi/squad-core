import { motion, AnimatePresence } from 'framer-motion'
import { Loader2, CheckCircle2, AlertCircle } from 'lucide-react'
import { cn } from '@/lib/utils'

interface LiveBannerProps {
  show: boolean
  type: 'indexing' | 'success' | 'error'
  message: string
  progress?: number
  subMessage?: string
}

export function LiveBanner({ show, type, message, progress, subMessage }: LiveBannerProps) {
  const getIcon = () => {
    switch (type) {
      case 'indexing':
        return <Loader2 className="w-5 h-5 animate-spin" />
      case 'success':
        return <CheckCircle2 className="w-5 h-5" />
      case 'error':
        return <AlertCircle className="w-5 h-5" />
    }
  }

  const getColors = () => {
    switch (type) {
      case 'indexing':
        return 'bg-primary-600 text-white'
      case 'success':
        return 'bg-success-500 text-white'
      case 'error':
        return 'bg-error-500 text-white'
    }
  }

  return (
    <AnimatePresence>
      {show && (
        <motion.div
          initial={{ height: 0, opacity: 0 }}
          animate={{ height: 'auto', opacity: 1 }}
          exit={{ height: 0, opacity: 0 }}
          transition={{ duration: 0.3 }}
          className="overflow-hidden"
        >
          <div className={cn('px-4 py-3', getColors())}>
            <div className="max-w-7xl mx-auto flex items-center gap-3">
              {getIcon()}
              <div className="flex-1 min-w-0">
                <div className="flex items-center gap-3">
                  <span className="font-medium">{message}</span>
                  {progress !== undefined && type === 'indexing' && (
                    <span className="text-sm opacity-75">{progress}%</span>
                  )}
                </div>
                {subMessage && (
                  <p className="text-sm opacity-75 truncate">{subMessage}</p>
                )}
              </div>
              {type === 'indexing' && progress !== undefined && (
                <div className="w-32 bg-white/20 rounded-full h-2 hidden sm:block">
                  <motion.div
                    className="bg-white h-2 rounded-full"
                    initial={{ width: 0 }}
                    animate={{ width: `${progress}%` }}
                    transition={{ duration: 0.5 }}
                  />
                </div>
              )}
            </div>
          </div>
        </motion.div>
      )}
    </AnimatePresence>
  )
}
