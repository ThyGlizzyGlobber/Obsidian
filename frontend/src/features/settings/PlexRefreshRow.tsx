import { useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { getPlexRefresh, startPlexRefresh } from '../../api/plex'
import { errorText, useToast } from '../../lib/toast'
import type { PlexRefresh } from '../../types/settings'
import SettingRow from './SettingRow'

const POLL_MS = 2000
const KEY = ['plex-refresh']

const running = (r?: PlexRefresh) => r?.state === 'scanning' || r?.state === 'checking'
const episodes = (n: number) => (n === 1 ? '1 episode' : `${n} episodes`)

function outcome({ gone, back, message }: PlexRefresh): string | undefined {
  const parts: string[] = []
  if (gone) parts.push(`${episodes(gone)} no longer there.`)
  if (back) parts.push(`${episodes(back)} back.`)
  if (message) parts.push(message)
  return parts.join(' ') || undefined
}

// Settings › Plex "Refresh Plex": for when something was deleted in Plex,
// or off the disk, and Obsidian still says it's there.
export default function PlexRefreshRow() {
  const queryClient = useQueryClient()
  const { toast } = useToast()
  const [starting, setStarting] = useState(false)
  // Also shows a refresh that was already going when this page opened.
  const query = useQuery({
    queryKey: KEY,
    queryFn: getPlexRefresh,
    refetchInterval: (q) => (running(q.state.data) ? POLL_MS : false),
  })
  const state = query.data?.state
  const busy = starting || running(query.data)

  // A plain loop rather than an effect on the query above: the scan can
  // take minutes, and whoever pressed this has usually gone to look at the
  // title by the time it ends. Leaving Settings mustn't leave that page on
  // the old answers.
  async function refresh() {
    setStarting(true)
    try {
      let now = await startPlexRefresh()
      queryClient.setQueryData(KEY, now)
      while (running(now)) {
        await new Promise((resolve) => setTimeout(resolve, POLL_MS))
        now = await getPlexRefresh()
        queryClient.setQueryData(KEY, now)
      }
      await queryClient.invalidateQueries()
      if (now.state === 'failed') toast({ tone: 'error', title: "Couldn't refresh Plex", body: now.message ?? undefined })
      else toast({ tone: 'ok', title: 'Plex refreshed', body: outcome(now) })
    } catch (err) {
      toast({ tone: 'error', title: "Couldn't refresh Plex", body: errorText(err) })
    } finally {
      setStarting(false)
    }
  }

  return (
    <SettingRow label="Refresh Plex" hint="Deleted something? This scans Plex's libraries and updates what shows as on Plex.">
      <button className="settings-btn secondary sm" disabled={busy} onClick={refresh}>
        {state === 'scanning' ? 'Scanning…' : busy ? 'Checking…' : 'Refresh now'}
      </button>
    </SettingRow>
  )
}
