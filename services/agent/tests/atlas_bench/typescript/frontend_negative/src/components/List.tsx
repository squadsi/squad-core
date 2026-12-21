export function List() {
  const params = new URLSearchParams(window.location.search);
  const id = params.get('id');
  fetch('/api/items', { method: 'GET' });
  return null;
}
