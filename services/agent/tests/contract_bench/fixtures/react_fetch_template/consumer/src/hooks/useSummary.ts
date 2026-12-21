const API_BASE = process.env.REACT_APP_API_BASE;

export async function fetchSummary(id: number) {
  const res = await fetch(`${API_BASE}/api/courses/${id}/summary`);
  return res.json();
}
