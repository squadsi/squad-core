const TOKEN = localStorage.getItem('admin_token') || ''

export async function api<T = any>(path: string, options: { method?: string; body?: any } = {}): Promise<T> {
  const res = await fetch(path, {
    method: options.method || 'GET',
    headers: {
      'Content-Type': 'application/json',
      'x-admin-token': TOKEN,
    },
    body: options.body ? JSON.stringify(options.body) : undefined,
  })
  if (res.status === 401) {
    // Redirect to login
    const token = prompt('Enter admin token:')
    if (token) {
      localStorage.setItem('admin_token', token)
      window.location.reload()
    }
    throw new Error('Unauthorized')
  }
  if (!res.ok) throw new Error(`HTTP ${res.status}`)
  return res.json()
}

export function setToken(token: string) {
  localStorage.setItem('admin_token', token)
}

export function getToken(): string {
  return localStorage.getItem('admin_token') || ''
}
