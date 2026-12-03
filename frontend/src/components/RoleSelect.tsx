import { useState } from 'react'
import { errorText, mutate, roleNames, type Role, type SourceFile } from '../api'

export function RoleSelect({ file, refresh, locked = false }: { file: SourceFile; refresh: () => Promise<void>; locked?: boolean }) {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  async function change(role: Role) {
    setBusy(true)
    setError('')
    try {
      await mutate('/files/' + file.sha256 + '/role', 'PATCH', { role, expected_role_version: file.role_version })
      await refresh()
      window.dispatchEvent(new Event('workspace-sync'))
    } catch (e) { setError(errorText(e)) } finally { setBusy(false) }
  }
  return <div className="role-controls"><select aria-label={file.original_name + '的业务角色'} value={file.role} disabled={busy || locked}
    onChange={e => void change(e.target.value as Role)}>
    {Object.entries(roleNames).map(([value, name]) => <option value={value} key={value}>{name}</option>)}
  </select>{file.role_review_required && !locked && <button className="btn secondary" disabled={busy || locked} onClick={() => void change(file.role)}>确认角色</button>}{error && <p className="error" role="alert">{error}</p>}</div>
}
