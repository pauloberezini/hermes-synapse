import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, waitFor, act } from '@testing-library/react';
import { ApprovalsModal } from './ApprovalsModal';

const summary = [{
  id: 7,
  agent_id: 'code',
  action_name: 'execute_command',
  description: 'code wants to run execute_command for step 1/2 (code).',
  status: 'PENDING',
  created_at: '2026-10-21T06:00:00Z',
  bundle_hash: 'a'.repeat(64),
  flags: ['tool_result_capped_600'],
  payload: '{"command":"ls"}',
}];

const detail = {
  ...summary[0],
  bundle: {
    plan: { agent: 'code', instructions: 'List files', step_index: 0, step_count: 2 },
    inputs: { command: 'ls' },
    upstream: [
      {
        kind: 'tool_result',
        name: 'web_search',
        excerpt: 'hello',
        sha256: 'b'.repeat(64),
        truncated: true,
        reason: 'tool_result_600',
      },
    ],
    flags: [],
  },
  decisions: [],
};

beforeEach(() => {
  globalThis.fetch = vi.fn(async (url: string, _init?: RequestInit) => {
    if (url.endsWith('/approvals/7/resolve')) {
      return new Response(JSON.stringify({ status: 'success' }), { status: 200 });
    }
    if (url.endsWith('/approvals/7')) {
      return new Response(JSON.stringify(detail), { status: 200 });
    }
    if (url.includes('/approvals')) {
      return new Response(JSON.stringify(summary), { status: 200 });
    }
    return new Response('{}', { status: 404 });
  }) as any;
});

describe('ApprovalsModal', () => {
  it('shows description, not just the tool name', async () => {
    render(<ApprovalsModal isOpen onClose={() => {}} />);
    expect(await screen.findByText(/wants to run execute_command for step 1\/2/)).toBeInTheDocument();
  });

  it('does not claim audit or evidence verification', async () => {
    render(<ApprovalsModal isOpen onClose={() => {}} />);
    expect(await screen.findByText(/Approve or reject gated tool calls/)).toBeInTheDocument();
    expect(screen.queryByText(/audit & evidence verification/i)).not.toBeInTheDocument();
  });

  it('lazy-loads evidence on expand and shows plan + truncation chip', async () => {
    render(<ApprovalsModal isOpen onClose={() => {}} />);
    fireEvent.click(await screen.findByRole('button', { name: /show evidence #7/i }));
    expect(await screen.findByText('List files')).toBeInTheDocument();
    expect(screen.getAllByText(/tool result capped at 600 chars/i).length).toBeGreaterThanOrEqual(1);
  });

  it('shows explicit empty state when plan is missing', async () => {
    const detailWithoutPlan = {
      ...detail,
      bundle: {
        ...detail.bundle,
        plan: null,
      },
    };
    globalThis.fetch = vi.fn(async (url: string) => {
      if (url.endsWith('/approvals/7')) {
        return new Response(JSON.stringify(detailWithoutPlan), { status: 200 });
      }
      if (url.includes('/approvals')) {
        return new Response(JSON.stringify(summary), { status: 200 });
      }
      return new Response('{}', { status: 404 });
    }) as any;

    render(<ApprovalsModal isOpen onClose={() => {}} />);
    fireEvent.click(await screen.findByRole('button', { name: /show evidence #7/i }));
    expect(await screen.findByText('No planner step attached')).toBeInTheDocument();
  });

  it('approve posts decision + note and calls onResolved', async () => {
    const onResolved = vi.fn();
    render(<ApprovalsModal isOpen onClose={() => {}} onResolved={onResolved} />);
    fireEvent.click(await screen.findByRole('button', { name: /show evidence #7/i }));
    fireEvent.change(await screen.findByPlaceholderText(/resolver note/i), { target: { value: 'ok' } });
    fireEvent.click(screen.getByRole('button', { name: /approve/i }));
    await waitFor(() => expect(onResolved).toHaveBeenCalled());
    const call = (fetch as any).mock.calls.find((c: any[]) => c[0].endsWith('/resolve'));
    expect(JSON.parse(call[1].body)).toEqual({ decision: 'APPROVED', resolver_note: 'ok' });
  });

  it('shows who approved on the list and in the expanded claim', async () => {
    const approved = [{
      ...summary[0],
      status: 'APPROVED',
      approver: 'alice',
    }];
    globalThis.fetch = vi.fn(async (url: string) => {
      if (url.endsWith('/approvals/7')) {
        return new Response(JSON.stringify({ ...detail, status: 'APPROVED', approver: 'alice' }), { status: 200 });
      }
      if (url.includes('/approvals')) {
        return new Response(JSON.stringify(approved), { status: 200 });
      }
      return new Response('{}', { status: 404 });
    }) as any;

    render(<ApprovalsModal isOpen onClose={() => {}} />);
    expect(await screen.findByText('by alice')).toBeInTheDocument();
    fireEvent.click(await screen.findByRole('button', { name: /show evidence #7/i }));
    expect(await screen.findByText(/Approver: alice/)).toBeInTheDocument();
    expect(screen.getByText('APPROVED')).toBeInTheDocument();
  });

  it('keeps CONSUMED and still names the human approver', async () => {
    globalThis.fetch = vi.fn(async (url: string) => {
      if (url.includes('/approvals')) {
        return new Response(JSON.stringify([{
          ...summary[0],
          status: 'CONSUMED',
          approver: 'alice',
        }]), { status: 200 });
      }
      return new Response('{}', { status: 404 });
    }) as any;

    render(<ApprovalsModal isOpen onClose={() => {}} />);
    expect(await screen.findByText('CONSUMED')).toBeInTheDocument();
    expect(screen.getByText('by alice')).toBeInTheDocument();
  });

  it('paints CONSUMED in slate, not the error red', async () => {
    globalThis.fetch = vi.fn(async (url: string) => {
      if (url.includes('/approvals')) {
        return new Response(JSON.stringify([{ ...summary[0], status: 'CONSUMED' }]), { status: 200 });
      }
      return new Response('{}', { status: 404 });
    }) as any;

    render(<ApprovalsModal isOpen onClose={() => {}} />);
    const chip = await screen.findByText('CONSUMED');
    const color = chip.style.color.replace(/\s/g, '').toLowerCase();
    expect(color).not.toMatch(/239,68,68|#ef4444/);
    expect(color).toMatch(/148,163,184|#94a3b8/);
  });

  it('refetches the open list when approval_update fires', async () => {
    render(<ApprovalsModal isOpen onClose={() => {}} />);
    await screen.findByText(/wants to run execute_command/);
    const before = (fetch as any).mock.calls.length;
    act(() => {
      window.dispatchEvent(new CustomEvent('approval_update'));
    });
    await waitFor(() => expect((fetch as any).mock.calls.length).toBeGreaterThan(before));
  });

  it('shows the agent name and the session id on the claim', async () => {
    const named = [{ ...summary[0], agent_id: 'chat42_sysops', agent_name: 'Sys Ops' }];
    const namedDetail = {
      ...detail,
      agent_id: 'chat42_sysops',
      agent_name: 'Sys Ops',
      bundle: { ...detail.bundle, flags: ['direct_route'] },
    };
    globalThis.fetch = vi.fn(async (url: string) => {
      if (url.endsWith('/approvals/7')) {
        return new Response(JSON.stringify(namedDetail), { status: 200 });
      }
      if (url.includes('/approvals')) {
        return new Response(JSON.stringify(named), { status: 200 });
      }
      return new Response('{}', { status: 404 });
    }) as any;

    render(<ApprovalsModal isOpen onClose={() => {}} />);
    expect(await screen.findByText(/Sys Ops/)).toBeInTheDocument();
    fireEvent.click(await screen.findByRole('button', { name: /show evidence #7/i }));
    expect(await screen.findByText(/session chat42_sysops/)).toBeInTheDocument();
    expect(await screen.findByText(/No planner chose this step/)).toBeInTheDocument();
  });

  it('never sends bundle_hash from the client', async () => {
    render(<ApprovalsModal isOpen onClose={() => {}} />);
    fireEvent.click(await screen.findByRole('button', { name: /show evidence #7/i }));
    fireEvent.click(await screen.findByRole('button', { name: /reject/i }));
    const call = (fetch as any).mock.calls.find((c: any[]) => c[0].endsWith('/resolve'));
    expect(JSON.parse(call[1].body)).not.toHaveProperty('bundle_hash');
  });
});
