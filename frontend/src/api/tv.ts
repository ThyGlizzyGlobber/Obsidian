import { postJson, request } from './client'
import type { TmdbListItem, TmdbListResponse, MovieTrailer } from '../types/movies'
import type { ShowOut, TvDetail } from '../types/tv'
import type { BulkDownloadBody, RequestOut } from '../types/requests'
import type { SeasonEpisodes } from '../types/features'

export function searchTv(query: string, providerId?: number | null) {
  return postJson<TmdbListItem[]>('/api/tv/search', { query, provider_id: providerId ?? null })
}

export function getTvDiscoverTrending(page = 1) {
  return request<TmdbListResponse>(`/api/tv/discover/trending?page=${page}`)
}

/** "This copy is broken" for a season already filed: every file the
 *  ledger holds for it is deleted and its release blacklisted, so the
 *  re-request that follows can't land on the same encode. */
export function rejectCurrentSeasonCopy(tmdbId: number, seasonNumber: number) {
  return request<{ removed: string[]; season_number: number }>(
    `/api/tv/${tmdbId}/seasons/${seasonNumber}/reject-current`,
    { method: 'POST' },
  )
}

export function getTvShow(tmdbId: number) {
  return request<TvDetail>(`/api/tv/${tmdbId}`)
}

export function getTvTrailer(tmdbId: number) {
  return request<MovieTrailer>(`/api/tv/${tmdbId}/trailer`)
}

// -- Show subscriptions --

export function listShows(status?: 'watching' | 'paused') {
  return request<ShowOut[]>(`/api/shows${status ? `?status=${status}` : ''}`)
}

export function createShow(tmdbId: number) {
  return postJson<ShowOut>('/api/shows', { tmdb_id: tmdbId })
}

export function deleteShow(id: number) {
  return request<{ deleted: true }>(`/api/shows/${id}`, { method: 'DELETE' })
}

// Keyed by tmdb_id (not the local show id) — the backend creates a paused
// show record behind the scenes on first use if one doesn't exist yet.
export function bulkDownload(tmdbId: number, body: BulkDownloadBody) {
  return postJson<RequestOut>(`/api/tv/${tmdbId}/bulk-download`, body)
}

// Per-episode status for one season (show page episode list) and a
// single-episode request.
export function getSeasonEpisodes(tmdbId: number, seasonNumber: number) {
  return request<SeasonEpisodes>(`/api/tv/${tmdbId}/season/${seasonNumber}/episodes`)
}

export function requestEpisode(tmdbId: number, seasonNumber: number, episodeNumber: number) {
  return request<RequestOut>(`/api/tv/${tmdbId}/episodes/${seasonNumber}/${episodeNumber}`, { method: 'POST' })
}

/** Whether the copy of an episode on Plex can be replaced from here, and
 *  if not, why. Asked when the dialog opens. */
export function getEpisodeCopy(tmdbId: number, seasonNumber: number, episodeNumber: number) {
  return request<{ available: boolean; reason: string | null }>(`/api/tv/${tmdbId}/episodes/${seasonNumber}/${episodeNumber}/copy`)
}

/** Get a different copy of an episode on Plex. `broken` deletes the
 *  current one now; otherwise it stays until the new one is ready. */
export function replaceEpisode(tmdbId: number, seasonNumber: number, episodeNumber: number, broken: boolean) {
  return postJson<RequestOut>(`/api/tv/${tmdbId}/episodes/${seasonNumber}/${episodeNumber}/replace`, { broken })
}
