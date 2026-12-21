import { Link, useLocation } from 'react-router-dom'
import {
  LayoutDashboard,
  Users,
  Activity,
  FileText,
  BarChart3,
  BrainCircuit,
  CreditCard,
  MessageSquare,
  Settings,
  Shield,
} from 'lucide-react'
import { cn } from '@/lib/utils'

const NAV_SECTIONS = [
  {
    title: 'Overview',
    items: [
      { to: '/', icon: LayoutDashboard, label: 'Dashboard' },
      { to: '/customers', icon: Users, label: 'Customers' },
    ],
  },
  {
    title: 'Operations',
    items: [
      { to: '/health', icon: Activity, label: 'Health' },
      { to: '/audit', icon: FileText, label: 'Audit Log' },
      { to: '/whatsapp', icon: MessageSquare, label: 'WhatsApp' },
    ],
  },
  {
    title: 'Intelligence',
    items: [
      { to: '/roi', icon: BarChart3, label: 'ROI' },
      { to: '/memory', icon: BrainCircuit, label: 'Agent Memory' },
    ],
  },
  {
    title: 'Billing',
    items: [
      { to: '/subscriptions', icon: CreditCard, label: 'Subscriptions' },
    ],
  },
  {
    title: 'System',
    items: [
      { to: '/settings', icon: Settings, label: 'Settings' },
      { to: '/security', icon: Shield, label: 'Security' },
    ],
  },
]

export function Sidebar() {
  const location = useLocation()

  return (
    <aside className="w-[260px] bg-gray-900 text-gray-300 flex flex-col fixed top-0 left-0 bottom-0 z-50">
      {/* Logo */}
      <div className="h-16 px-5 flex items-center border-b border-gray-800">
        <Link to="/" className="flex items-center gap-3">
          <div className="w-9 h-9 bg-gradient-to-br from-orange-500 to-red-600 rounded-lg flex items-center justify-center text-white font-bold text-lg shadow-lg">
            S
          </div>
          <div>
            <span className="font-bold text-base text-white tracking-tight">SquadCode</span>
            <span className="text-[10px] uppercase tracking-widest text-orange-400 block -mt-0.5">Admin</span>
          </div>
        </Link>
      </div>

      {/* Navigation */}
      <nav className="flex-1 overflow-y-auto p-3 space-y-5 mt-2">
        {NAV_SECTIONS.map(section => (
          <div key={section.title}>
            <div className="text-[10px] font-semibold uppercase tracking-widest text-gray-500 px-3 mb-1.5">
              {section.title}
            </div>
            <div className="space-y-0.5">
              {section.items.map(item => {
                const isActive = location.pathname === item.to ||
                  (item.to !== '/' && location.pathname.startsWith(item.to))
                return (
                  <Link
                    key={item.to}
                    to={item.to}
                    className={cn(
                      'flex items-center gap-3 px-3 py-2 rounded-lg text-sm font-medium transition-all duration-150',
                      isActive
                        ? 'bg-gray-800 text-white'
                        : 'text-gray-400 hover:bg-gray-800/50 hover:text-gray-200'
                    )}
                  >
                    <item.icon className="w-4.5 h-4.5" />
                    <span>{item.label}</span>
                  </Link>
                )
              })}
            </div>
          </div>
        ))}
      </nav>

      {/* Footer */}
      <div className="p-4 border-t border-gray-800 text-xs text-gray-500">
        SquadCode v1.1.0
      </div>
    </aside>
  )
}
