import { BrowserRouter, Routes, Route } from 'react-router-dom'
import { Sidebar } from '@/components/layout/Sidebar'
import { DashboardPage } from '@/pages/Dashboard'
import { CustomersPage } from '@/pages/Customers'
import { CustomerDetailPage } from '@/pages/CustomerDetail'
import { HealthPage } from '@/pages/Health'
import { AuditLogPage } from '@/pages/AuditLog'
import { WhatsAppPage } from '@/pages/WhatsApp'
import { ROIPage } from '@/pages/ROI'
import { MemoryPage } from '@/pages/Memory'
import { SubscriptionsPage } from '@/pages/Subscriptions'
import { SettingsPage } from '@/pages/Settings'
import { SecurityPage } from '@/pages/Security'

export default function App() {
  return (
    <BrowserRouter basename="/admin">
      <div className="min-h-screen bg-gray-950">
        <Sidebar />
        <main className="ml-[260px] p-6">
          <div className="max-w-7xl mx-auto">
            <Routes>
              <Route path="/" element={<DashboardPage />} />
              <Route path="/customers" element={<CustomersPage />} />
              <Route path="/customers/:id" element={<CustomerDetailPage />} />
              <Route path="/health" element={<HealthPage />} />
              <Route path="/audit" element={<AuditLogPage />} />
              <Route path="/whatsapp" element={<WhatsAppPage />} />
              <Route path="/roi" element={<ROIPage />} />
              <Route path="/memory" element={<MemoryPage />} />
              <Route path="/subscriptions" element={<SubscriptionsPage />} />
              <Route path="/settings" element={<SettingsPage />} />
              <Route path="/security" element={<SecurityPage />} />
            </Routes>
          </div>
        </main>
      </div>
    </BrowserRouter>
  )
}
