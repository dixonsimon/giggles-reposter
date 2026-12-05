import { execFileSync } from 'node:child_process'
import { existsSync, mkdirSync, readFileSync, readdirSync, writeFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { basename, dirname, extname, join, resolve } from 'node:path'

const root = resolve(dirname(fileURLToPath(import.meta.url)), '..')
const configPath = join(root, 'config.json')
const dataDir = join(root, 'data')
const mediaDir = join(root, 'media')
const statePath = join(dataDir, 'state.json')

function die(message) {
  console.error(`Error: ${message}`)
  process.exit(1)
}

function readJson(path, fallback) {
  if (!existsSync(path)) return fallback
  try { return JSON.parse(readFileSync(path, 'utf8')) }
  catch { die(`Could not parse ${basename(path)}.`) }
}

function saveJson(path, value) {
  mkdirSync(dirname(path), { recursive: true })
  writeFileSync(path, `${JSON.stringify(value, null, 2)}\n`, 'utf8')
}

function loadConfig() {
  if (!existsSync(configPath)) die('Copy config.example.json to config.json first.')
  const config = readJson(configPath, {})
  if (!Array.isArray(config.sources) || config.sources.length === 0) die('config.json needs at least one source URL.')
  if (typeof config.caption !== 'string') die('config.json needs a caption string.')
  return config
}

function ytdlp(args) {
  const binary = process.env.YT_DLP_BIN || 'yt-dlp'
  const cookieBrowser = process.env.YT_DLP_COOKIES_FROM_BROWSER?.trim()
  if (cookieBrowser && !/^[a-z]+$/i.test(cookieBrowser)) die('YT_DLP_COOKIES_FROM_BROWSER must be a browser name such as chrome.')
  const cookieArgs = cookieBrowser ? ['--cookies-from-browser', cookieBrowser] : []
  try { return execFileSync(binary, [...cookieArgs, ...args], { encoding: 'utf8', stdio: ['ignore', 'pipe', 'pipe'] }) }
  catch (error) {
    const detail = error.stderr?.toString().trim() || error.message
    die(`yt-dlp failed. ${detail}`)
  }
}

function newestFromSource(sourceUrl) {
  const output = ytdlp(['--no-warnings', '--playlist-end', '1', '--dump-single-json', '--no-download', sourceUrl])
  const item = JSON.parse(output)
  const entry = item.entries?.[0] || item
  const url = entry.webpage_url || entry.original_url || entry.url
  if (!url || !entry.id) die(`No Reel could be identified for ${sourceUrl}.`)
  return {
    source: sourceUrl,
    instagramId: String(entry.id),
    url,
    title: entry.title || '',
    timestamp: Number(entry.timestamp || entry.release_timestamp || entry.upload_date || 0) || 0
  }
}

function download(candidate) {
  mkdirSync(mediaDir, { recursive: true })
  const template = join(mediaDir, `${candidate.instagramId}.%(ext)s`)
  ytdlp(['--no-warnings', '--no-playlist', '--write-info-json', '-o', template, candidate.url])
  const prefix = `${candidate.instagramId}.`
  const files = readdirSync(mediaDir).filter((name) => name.startsWith(prefix) && ['.mp4', '.webm', '.mov', '.mkv'].includes(extname(name).toLowerCase()))
  if (files.length !== 1) die('Download completed but the video file could not be located.')
  return join(mediaDir, files[0])
}

function state() { return readJson(statePath, { posts: [] }) }

function arg(name) {
  const prefix = `--${name}=`
  return process.argv.find((value) => value.startsWith(prefix))?.slice(prefix.length)
}

async function prepare() {
  const config = loadConfig()
  const saved = state()
  const candidates = config.sources.map(newestFromSource)
  candidates.sort((a, b) => b.timestamp - a.timestamp)
  const candidate = candidates.find((item) => !saved.posts.some((post) => post.instagramId === item.instagramId))
  if (!candidate) {
    console.log('No new Reel found. Every latest source video is already handled.')
    return
  }
  const videoPath = download(candidate)
  const post = {
    id: `${candidate.instagramId}-${Date.now()}`,
    ...candidate,
    videoPath,
    caption: config.caption,
    status: 'prepared',
    preparedAt: new Date().toISOString()
  }
  saved.posts.push(post)
  saveJson(statePath, saved)
  console.log(`Prepared ${post.id}`)
  console.log(`Video: ${post.videoPath}`)
  console.log('Review it, then publish with: node src/giggles-reposter.mjs publish --id=' + post.id + ' --confirm')
}

async function publish() {
  const id = arg('id')
  if (!id) die('Pass the prepared post ID: --id=POST_ID')
  if (!process.argv.includes('--confirm')) die('Publishing is account-visible. Re-run with --confirm after reviewing the video.')
  const token = process.env.GIGGLES_ACCESS_TOKEN?.trim()
  if (!token) die('Set GIGGLES_ACCESS_TOKEN in this terminal. Never place it in config.json or source code.')
  const config = loadConfig()
  const publisher = config.publisher || {}
  if (!publisher.postUrl) die('publisher.postUrl is blank. Configure it only from Giggles-approved upload documentation.')
  const saved = state()
  const post = saved.posts.find((item) => item.id === id)
  if (!post) die(`No prepared post matches ${id}.`)
  if (post.status === 'published') die('This post has already been marked published.')
  if (!existsSync(post.videoPath)) die('The prepared local video file is missing.')

  const form = new FormData()
  form.set(publisher.videoField || 'video', new Blob([readFileSync(post.videoPath)], { type: 'video/mp4' }), basename(post.videoPath))
  form.set(publisher.captionField || 'caption', post.caption)
  for (const [key, value] of Object.entries(publisher.extraFields || {})) form.set(key, String(value))
  const response = await fetch(publisher.postUrl, {
    method: 'POST',
    headers: { Authorization: `Bearer ${token.replace(/^Bearer\\s+/i, '')}` },
    body: form
  })
  const responseText = await response.text()
  if (!response.ok) die(`Giggles rejected the upload (${response.status}). The post remains prepared. ${responseText.slice(0, 300)}`)
  post.status = 'published'
  post.publishedAt = new Date().toISOString()
  post.publisherResponse = responseText.slice(0, 1000)
  saveJson(statePath, saved)
  console.log('Published and recorded successfully.')
}

const command = process.argv[2]
if (command === 'prepare') await prepare()
else if (command === 'publish') await publish()
else die('Use: prepare | publish --id=POST_ID --confirm')
