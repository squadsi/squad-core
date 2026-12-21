import { useState, useEffect, useCallback } from 'react'
import { motion } from 'framer-motion'
import {
  MessageSquare,
  RefreshCw,
  Smartphone,
  QrCode,
  LogOut,
  CheckCircle2,
  Loader2,
  AlertCircle,
  Phone
} from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Card, CardHeader, CardTitle, CardBody } from '@/components/ui/card'
import { Badge } from '@/components/ui/badge'
import { cn } from '@/lib/utils'
import {
  fetchWhatsAppStatus,
  fetchWhatsAppQR,
  connectWhatsApp,
  disconnectWhatsApp,
  logoutWhatsApp,
  pairWhatsApp,
  type WhatsAppStatus
} from '@/lib/api'

export function WhatsAppPage() {
  const [status, setStatus] = useState<WhatsAppStatus | null>(null)
  const [qrCode, setQrCode] = useState<string | null>(null)
  const [loading, setLoading] = useState(true)
  const [connecting, setConnecting] = useState(false)
  const [pairingPhone, setPairingPhone] = useState('')
  const [pairingCode, setPairingCode] = useState<string | null>(null)
  const [showPairingInput, setShowPairingInput] = useState(false)

  const loadStatus = useCallback(async () => {
    try {
      const data = await fetchWhatsAppStatus()
      setStatus(data)

      if (data.status === 'qr_pending' || data.hasQR) {
        const qrData = await fetchWhatsAppQR()
        setQrCode(qrData.qr || null)
      } else {
        setQrCode(null)
      }
    } catch (err) {
      console.error('Failed to load WhatsApp status:', err)
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    loadStatus()
    // Only poll fast when waiting for QR scan
    const needsFastPoll = status?.status === 'qr_pending' || status?.status === 'connecting'
    const interval = setInterval(loadStatus, needsFastPoll ? 4000 : 15000)
    return () => clearInterval(interval)
  }, [loadStatus, status?.status])

  const handleConnect = async () => {
    setConnecting(true)
    try {
      await connectWhatsApp()
      setTimeout(loadStatus, 2000)
    } catch (err) {
      console.error('Failed to connect:', err)
    } finally {
      setConnecting(false)
    }
  }

  const handleDisconnect = async () => {
    try {
      await disconnectWhatsApp()
      loadStatus()
    } catch (err) {
      console.error('Failed to disconnect:', err)
    }
  }

  const handleLogout = async () => {
    if (!confirm('This clears the session. You will need to reconnect.')) return
    try {
      await logoutWhatsApp()
      setTimeout(loadStatus, 1000)
    } catch (err) {
      console.error('Failed to logout:', err)
    }
  }

  const handlePair = async () => {
    const phone = pairingPhone.replace(/\D/g, '')
    if (!phone) return

    try {
      const result = await pairWhatsApp(phone)
      if (result.code) {
        setPairingCode(result.code)
        setShowPairingInput(false)
      }
    } catch (err) {
      console.error('Failed to pair:', err)
    }
  }

  const getStatusConfig = (s: string) => {
    switch (s) {
      case 'connected':
        return {
          label: 'Connected',
          color: 'bg-success-500',
          icon: CheckCircle2,
          variant: 'success' as const
        }
      case 'qr_pending':
        return {
          label: 'Scan QR Code',
          color: 'bg-primary-500 animate-pulse',
          icon: QrCode,
          variant: 'default' as const
        }
      case 'connecting':
        return {
          label: 'Connecting...',
          color: 'bg-warning-500 animate-pulse',
          icon: Loader2,
          variant: 'warning' as const
        }
      default:
        return {
          label: 'Disconnected',
          color: 'bg-gray-400',
          icon: AlertCircle,
          variant: 'default' as const
        }
    }
  }

  if (loading) {
    return (
      <div className="flex items-center justify-center min-h-[60vh]">
        <Loader2 className="w-8 h-8 animate-spin text-gray-400" />
      </div>
    )
  }

  const statusConfig = status ? getStatusConfig(status.status) : getStatusConfig('disconnected')
  const StatusIcon = statusConfig.icon

  return (
    <motion.div
      initial={{ opacity: 0 }}
      animate={{ opacity: 1 }}
      transition={{ duration: 0.3 }}
    >
      <div className="flex items-center justify-between mb-8">
        <div>
          <h1 className="text-2xl font-bold text-gray-900">WhatsApp Connection</h1>
          <p className="text-gray-500 mt-1">Manage your WhatsApp bot connection</p>
        </div>
        <Button variant="secondary" size="sm" onClick={loadStatus}>
          <RefreshCw className="w-4 h-4" />
          Refresh
        </Button>
      </div>

      <div className="max-w-xl">
        <Card>
          <CardBody>
            {/* Status */}
            <div className="flex items-center gap-4 mb-6">
              <div className={cn(
                'w-12 h-12 rounded-xl flex items-center justify-center',
                status?.status === 'connected' ? 'bg-success-50' : 'bg-gray-100'
              )}>
                <MessageSquare className={cn(
                  'w-6 h-6',
                  status?.status === 'connected' ? 'text-success-600' : 'text-gray-400'
                )} />
              </div>
              <div className="flex-1">
                <div className="flex items-center gap-3">
                  <div className={cn('w-3 h-3 rounded-full', statusConfig.color)} />
                  <span className="font-semibold text-gray-900">{statusConfig.label}</span>
                  <Badge variant={statusConfig.variant}>{status?.status || 'unknown'}</Badge>
                </div>
                {status?.connectedPhone && (
                  <p className="text-sm text-gray-500 mt-1 font-mono">
                    Phone: +{status.connectedPhone}
                  </p>
                )}
              </div>
            </div>

            {/* Connected State */}
            {status?.status === 'connected' && (
              <motion.div
                initial={{ opacity: 0, y: 10 }}
                animate={{ opacity: 1, y: 0 }}
                className="bg-success-50 border border-success-200 rounded-xl p-4 mb-6"
              >
                <div className="flex items-center gap-2 text-success-700">
                  <CheckCircle2 className="w-5 h-5" />
                  <span className="font-medium">WhatsApp is connected and ready</span>
                </div>
                <p className="text-success-600 text-sm mt-1">
                  Messages will be processed automatically
                </p>
              </motion.div>
            )}

            {/* QR Code */}
            {qrCode && status?.status !== 'connected' && !pairingCode && (
              <motion.div
                initial={{ opacity: 0, scale: 0.95 }}
                animate={{ opacity: 1, scale: 1 }}
                className="border border-gray-200 rounded-xl p-6 mb-6 text-center bg-gray-50"
              >
                <p className="text-sm text-gray-600 mb-4">
                  Open WhatsApp → Linked Devices → Link a Device → Scan QR
                </p>
                <img
                  src={qrCode}
                  alt="WhatsApp QR Code"
                  className="w-48 h-48 mx-auto rounded-lg bg-white p-2"
                />
                <p className="text-xs text-gray-400 mt-3">
                  QR expires every 30s — refreshes automatically
                </p>
              </motion.div>
            )}

            {/* Pairing Code */}
            {pairingCode && (
              <motion.div
                initial={{ opacity: 0, scale: 0.95 }}
                animate={{ opacity: 1, scale: 1 }}
                className="border border-primary-200 rounded-xl p-6 mb-6 text-center bg-primary-50"
              >
                <p className="text-sm text-gray-600 mb-4">
                  Open WhatsApp → Linked Devices → Link with phone number → Enter this code:
                </p>
                <div className="text-4xl font-bold tracking-[0.3em] text-primary-600 font-mono">
                  {pairingCode}
                </div>
                <p className="text-xs text-gray-400 mt-3">
                  Code expires in ~60 seconds
                </p>
                <Button
                  variant="secondary"
                  size="sm"
                  className="mt-4"
                  onClick={() => {
                    setPairingCode(null)
                    setShowPairingInput(false)
                  }}
                >
                  Cancel
                </Button>
              </motion.div>
            )}

            {/* Pairing Input */}
            {showPairingInput && !pairingCode && (
              <motion.div
                initial={{ opacity: 0, y: 10 }}
                animate={{ opacity: 1, y: 0 }}
                className="mb-6"
              >
                <p className="text-sm text-gray-600 mb-3">
                  Enter the phone number of the WhatsApp account to link:
                </p>
                <div className="flex gap-2">
                  <input
                    type="tel"
                    value={pairingPhone}
                    onChange={e => setPairingPhone(e.target.value)}
                    placeholder="e.g. 97336168308 (no +)"
                    className="flex-1 px-4 py-2 border border-gray-200 rounded-lg text-sm focus:outline-none focus:ring-2 focus:ring-primary-500 focus:border-transparent"
                  />
                  <Button onClick={handlePair}>Get Code</Button>
                  <Button variant="secondary" onClick={() => setShowPairingInput(false)}>
                    Cancel
                  </Button>
                </div>
              </motion.div>
            )}

            {/* Actions */}
            <div className="flex flex-wrap gap-3">
              {status?.status !== 'connected' && !showPairingInput && !pairingCode && (
                <>
                  <Button onClick={handleConnect} disabled={connecting}>
                    {connecting ? (
                      <Loader2 className="w-4 h-4 animate-spin" />
                    ) : (
                      <QrCode className="w-4 h-4" />
                    )}
                    QR Code
                  </Button>
                  <Button variant="secondary" onClick={() => setShowPairingInput(true)}>
                    <Phone className="w-4 h-4" />
                    Phone Number
                  </Button>
                </>
              )}
              {status?.status === 'connected' && (
                <Button variant="secondary" onClick={handleDisconnect}>
                  <Smartphone className="w-4 h-4" />
                  Disconnect
                </Button>
              )}
              <Button variant="ghost" onClick={handleLogout} className="text-error-600 hover:bg-error-50">
                <LogOut className="w-4 h-4" />
                Clear Session
              </Button>
            </div>
          </CardBody>
        </Card>
      </div>
    </motion.div>
  )
}
