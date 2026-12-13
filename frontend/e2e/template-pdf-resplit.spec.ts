/**
 * E2E (#690): real browser PDF upload + retained-PDF re-split.
 *
 * Covers:
 * 1) TemplateSetupPage file input uploads a real 3-page PDF
 * 2) Split creates 3 assets; original PDF stays; scratch is cleaned
 * 3) Deleting one asset then clicking「重新拆页」restores the missing page
 * 4) After removing the retained PDF, re-split fails with a clear expired toast
 *
 * Split itself is deterministic (no LLM). Analyze tasks may still enqueue but
 * are not awaited here.
 */
import * as fs from 'fs'
import * as path from 'path'
import { test, expect } from '@playwright/test'
import {
  createProject,
  deleteAsset,
  listTemplateAssetsPayload,
  pollTask,
  resplitPdf,
} from './helpers/seed-template-project'

const BASE_URL = process.env.BASE_URL || 'http://localhost:3011'
const BACKEND_URL = BASE_URL.replace(/:\d+$/, (m) => `:${parseInt(m.slice(1)) + 2000}`)
const CWD = process.cwd()
const FRONTEND_DIR = CWD.endsWith('frontend') ? CWD : path.join(CWD, 'frontend')
const PDF_FIXTURE = path.join(FRONTEND_DIR, 'e2e', 'fixtures', 'test-3-page.pdf')
const UPLOADS_ROOT = path.join(FRONTEND_DIR, '..', 'uploads')

test.beforeEach(async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem('hasSeenHelpModal', 'true'))
})

test('browser PDF upload then re-split from retained original', async ({ page }) => {
  test.setTimeout(180000)

  const projectId = await createProject(BACKEND_URL, { multi: true })
  await page.goto(`${BASE_URL}/project/${projectId}/template-setup`)
  await page.waitForLoadState('networkidle')
  await expect(page.getByText(/模板配置|Template Setup/)).toBeVisible()

  // Real browser upload via hidden file input (accept=application/pdf).
  const pdfInput = page.locator('input[type="file"][accept="application/pdf"]')
  await expect(pdfInput).toHaveCount(1)
  await pdfInput.setInputFiles(PDF_FIXTURE)

  // Split can finish quickly; prefer outcome assertions over the transient
  // "PDF 解析中…" / "Splitting PDF…" loading label.
  await expect
    .poll(
      async () => {
        const payload = await listTemplateAssetsPayload(BACKEND_URL, projectId)
        return payload.assets.filter((a) => a.source === 'pdf_split').length
      },
      { timeout: 120000, intervals: [1500] }
    )
    .toBe(3)

  await expect(page.getByText(/来自 PDF|From PDF/)).toBeVisible({ timeout: 30000 })
  await expect
    .poll(async () => page.locator('img[alt]').count(), {
      timeout: 30000,
      intervals: [1000],
    })
    .toBeGreaterThanOrEqual(3)

  const afterUpload = await listTemplateAssetsPayload(BACKEND_URL, projectId)
  expect(afterUpload.retained_pdfs?.length).toBeGreaterThanOrEqual(1)
  const sourcePdfId = afterUpload.retained_pdfs![0].source_pdf_id
  expect(sourcePdfId).toBeTruthy()

  const pdfOnDisk = path.join(UPLOADS_ROOT, projectId, 'template-pdf', `${sourcePdfId}.pdf`)
  const scratchDir = path.join(UPLOADS_ROOT, projectId, 'template-pdf', sourcePdfId)
  expect(fs.existsSync(pdfOnDisk), 'original PDF should remain after split').toBe(true)
  expect(fs.existsSync(scratchDir), 'scratch dir should be removed after split').toBe(false)

  // Re-split entry is visible on the PDF group while the original is retained.
  const resplitButton = page.getByRole('button', { name: /重新拆页|Re-split PDF/ }).first()
  await expect(resplitButton).toBeVisible()

  // Delete one imported page, then recover it via UI re-split.
  const victim = afterUpload.assets.find((a) => a.source === 'pdf_split')
  expect(victim).toBeTruthy()
  await deleteAsset(BACKEND_URL, projectId, victim.id)
  await expect
    .poll(async () => (await listTemplateAssetsPayload(BACKEND_URL, projectId)).assets.length, {
      timeout: 15000,
    })
    .toBe(2)

  await page.reload()
  await page.waitForLoadState('networkidle')
  await expect(page.getByRole('button', { name: /重新拆页|Re-split PDF/ }).first()).toBeVisible()
  await page.getByRole('button', { name: /重新拆页|Re-split PDF/ }).first().click()

  await expect
    .poll(
      async () => {
        const payload = await listTemplateAssetsPayload(BACKEND_URL, projectId)
        return payload.assets.filter((a) => a.source === 'pdf_split').length
      },
      { timeout: 120000, intervals: [1500] }
    )
    .toBe(3)

  await expect(page.getByText(/重新拆页完成|Re-split completed/)).toBeVisible({ timeout: 30000 })

  // Expiry path: remove retained PDF then re-split must fail clearly.
  fs.unlinkSync(pdfOnDisk)
  const missing = await resplitPdf(BACKEND_URL, projectId, sourcePdfId)
  expect(missing.status).toBe(404)
  expect(missing.code).toBe('TEMPLATE_PDF_NOT_FOUND')

  await page.reload()
  await page.waitForLoadState('networkidle')
  // Without a retained PDF, the re-split button on the PDF group should be gone.
  await expect(page.getByRole('button', { name: /重新拆页|Re-split PDF/ })).toHaveCount(0)
})

test('API upload + poll still completes for fixture PDF', async () => {
  test.setTimeout(120000)
  const { uploadPdf } = await import('./helpers/seed-template-project')
  const projectId = await createProject(BACKEND_URL, { multi: true })
  const splitTaskId = await uploadPdf(BACKEND_URL, projectId, 'test-3-page.pdf')
  const splitTask = await pollTask(BACKEND_URL, projectId, splitTaskId, { timeoutMs: 120000 })
  expect(splitTask.status).toBe('COMPLETED')
  expect(splitTask.progress?.completed).toBe(3)
  expect(splitTask.progress?.source_pdf_id).toBe(splitTaskId)

  const payload = await listTemplateAssetsPayload(BACKEND_URL, projectId)
  expect(payload.assets).toHaveLength(3)
  expect(payload.retained_pdfs?.some((p) => p.source_pdf_id === splitTaskId)).toBe(true)
})
