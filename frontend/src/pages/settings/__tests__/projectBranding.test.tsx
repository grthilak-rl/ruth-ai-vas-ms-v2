// @vitest-environment jsdom
/**
 * Report branding per project:
 * - Settings -> Reports edits the current project's branding and says so,
 *   also while a past project is being viewed;
 * - Settings -> Project offers "Edit branding" on past projects only, and
 *   that editor talks to the project's own endpoints;
 * - Start shows the customer name it will copy, and sends one only when
 *   the admin changed it.
 */

import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ProjectViewContext, type ProjectView } from '../../../state/project/projectView';
import type { ProjectBrief } from '../../../state/project/projectsApi';

const reports = vi.hoisted(() => ({
  getReportBranding: vi.fn(),
  setCustomerName: vi.fn(),
  uploadLogo: vi.fn(),
  deleteLogo: vi.fn(),
  fetchLogoUrl: vi.fn(),
}));
vi.mock('../../../state/api/customerReports', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../../../state/api/customerReports')>()),
  ...reports,
}));
const admin = vi.hoisted(() => ({ fetchStartPreflight: vi.fn(), startNextProject: vi.fn() }));
vi.mock('../../admin/adminApi', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../../admin/adminApi')>()),
  ...admin,
}));

const { BrandingEditor } = await import('../SettingsBrandingTab');
const { ProjectsTable, StartNextProject } = await import('../SettingsProjectTab');

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

let root: Root | null = null;
let container: HTMLDivElement;

beforeEach(() => {
  container = document.createElement('div');
  document.body.appendChild(container);
  reports.fetchLogoUrl.mockResolvedValue(null);
});

afterEach(() => {
  act(() => root?.unmount());
  root = null;
  container.remove();
  vi.clearAllMocks();
});

const brief = (slug: string, name: string, state: string): ProjectBrief =>
  ({ id: `id-${slug}`, slug, name, state, started_at: '2026-10-16T00:00:00Z', ended_at: null,
     is_current: state === 'active' }) as ProjectBrief;
const HPCL = brief('hpcl', 'HPCL', 'ended');
const BPCL = brief('bpcl', 'BPCL', 'active');

function view(over: Partial<ProjectView> = {}): ProjectView {
  return {
    viewed: null, viewedSlug: null, current: BPCL, projects: [BPCL, HPCL], unknownSlug: null,
    openProject: () => undefined, exitProject: () => undefined, ...over,
  };
}

async function render(node: React.ReactNode, v: ProjectView = view()) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  await act(async () => {
    root = createRoot(container);
    root.render(
      <QueryClientProvider client={client}>
        <ProjectViewContext.Provider value={v}>{node}</ProjectViewContext.Provider>
      </QueryClientProvider>
    );
  });
  await act(async () => {
    await new Promise((r) => setTimeout(r, 0));
  });
}

const text = () => container.textContent ?? '';
const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!;
async function type(input: HTMLInputElement, value: string) {
  await act(async () => {
    setter.call(input, value);
    input.dispatchEvent(new Event('input', { bubbles: true }));
  });
}
const settle = () => act(async () => { await new Promise((r) => setTimeout(r, 0)); });

function branding(over: Record<string, unknown> = {}) {
  return { project_name: 'BPCL', project_slug: 'bpcl', is_current: true, customer_name: 'BPCL',
           has_logo: false, updated_by: null, updated_at: null, ...over };
}

describe('Settings -> Reports', () => {
  it('edits the current project and names it', async () => {
    reports.getReportBranding.mockResolvedValue(branding());
    await render(<BrandingEditor />);
    expect(reports.getReportBranding).toHaveBeenCalledWith(undefined);
    expect(text()).toContain('Report branding: BPCL (current project)');
    expect(text()).not.toContain('You are viewing');
  });

  it('says it still edits the current project while a past one is viewed', async () => {
    reports.getReportBranding.mockResolvedValue(branding());
    await render(<BrandingEditor />, view({ viewed: HPCL, viewedSlug: 'hpcl' }));
    expect(text()).toContain('You are viewing HPCL; this edits the current project, BPCL.');
  });
});

describe('Settings -> Project: Edit branding', () => {
  const summaries = [
    { ...BPCL, started_by: 't', ended_by: null, archive_batch_id: null, backup_path: null, customer_name: 'BPCL' },
    { ...HPCL, started_by: 't', ended_by: null, archive_batch_id: null, backup_path: null, customer_name: 'HPCL' },
  ];
  const buttons = () =>
    [...container.querySelectorAll('button')].filter((b) => b.textContent === 'Edit branding');

  it('is offered on past projects only, to admins', async () => {
    await render(<ProjectsTable admin={summaries as never} />);
    expect(buttons()).toHaveLength(1);
    expect(buttons()[0].closest('tr')!.textContent).toContain('HPCL');
    act(() => root?.unmount());
    root = null;
    await render(<ProjectsTable />);
    expect(buttons()).toHaveLength(0);
  });

  it("opens the project's own editor and saves to it", async () => {
    reports.getReportBranding.mockResolvedValue(
      branding({ project_name: 'HPCL', project_slug: 'hpcl', is_current: false, customer_name: 'HPCL' })
    );
    reports.setCustomerName.mockResolvedValue(branding({ project_name: 'HPCL', customer_name: 'HPCL Mumbai' }));
    await render(<ProjectsTable admin={summaries as never} />);
    await act(async () => buttons()[0].click());
    await settle();
    expect(reports.getReportBranding).toHaveBeenCalledWith('hpcl');
    expect(text()).toContain('Report branding: HPCL');
    expect(text()).not.toContain('(current project)');
    const input = container.querySelector<HTMLInputElement>('.branding input:not([type="file"])')!;
    expect(input.value).toBe('HPCL');
    await type(input, 'HPCL Mumbai');
    await act(async () => container.querySelector<HTMLFormElement>('.branding form')!.requestSubmit());
    await settle();
    expect(reports.setCustomerName).toHaveBeenCalledWith('HPCL Mumbai', 'hpcl');
  });
});

describe('Start copies the branding', () => {
  const cam = {
    name: 'CAM', vas_device_id: 'vas-CAM', device_id: 'dev-CAM', vas_enabled_now: false,
    intent: null, intent_models: 0, live_session: false, actions: [], vas_change: false,
  };
  beforeEach(() => {
    admin.fetchStartPreflight.mockResolvedValue({
      can_proceed: true, blocked_reason: null, blockers: [], current_project: null, last_project: null,
      cameras: [cam], backup_dir: '/b', effects: [],
      branding_from: { project_name: 'HPCL', customer_name: 'HPCL', has_logo: true },
    });
    admin.startNextProject.mockResolvedValue({ id: 'j', state: 'queued', stages: [] });
  });

  async function fill(customer?: string) {
    const [name, confirm, cust] = container.querySelectorAll<HTMLInputElement>('input[type="text"]');
    await type(name, 'BPCL');
    await type(confirm, 'BPCL');
    if (customer !== undefined) await type(cust, customer);
    await act(async () => container.querySelector<HTMLInputElement>('input[aria-label="Run CAM"]')!.click());
    await act(async () => container.querySelector<HTMLButtonElement>('button[type="submit"]')!.click());
    await settle();
  }

  it('shows what it copies and keeps it when untouched', async () => {
    await render(<StartNextProject last={null} busy={false} onQueued={() => {}} />);
    expect(text()).toContain('Copied from HPCL, with its logo.');
    const cust = container.querySelectorAll<HTMLInputElement>('input[type="text"]')[2];
    expect(cust.value).toBe('HPCL');
    await fill();
    expect(admin.startNextProject.mock.calls[0][0]).not.toHaveProperty('customer_name');
  });

  it('sends a changed customer name', async () => {
    await render(<StartNextProject last={null} busy={false} onQueued={() => {}} />);
    await fill(' BPCL ');
    expect(admin.startNextProject.mock.calls[0][0]).toMatchObject({ customer_name: 'BPCL' });
  });
});
