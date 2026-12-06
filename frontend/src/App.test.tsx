import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, waitFor, act } from '@testing-library/react';
import App from './App';

// Mock WebSockets
let lastWs: MockWebSocket | null = null;
class MockWebSocket {
  static CONNECTING = 0;
  static OPEN = 1;
  static CLOSING = 2;
  static CLOSED = 3;
  url: string;
  readyState = MockWebSocket.OPEN;
  onopen: (() => void) | null = null;
  onclose: ((event?: { code: number; reason: string }) => void) | null = null;
  onmessage: ((event: any) => void) | null = null;
  send = vi.fn();
  close = vi.fn();
  addEventListener = vi.fn((_event: string, _cb: any) => {});
  removeEventListener = vi.fn((_event: string, _cb: any) => {});

  constructor(url: string) {
    this.url = url;
    // eslint-disable-next-line @typescript-eslint/no-this-alias
    lastWs = this;
    setTimeout(() => {
      if (this.onopen) this.onopen();
    }, 10);
  }
}

vi.stubGlobal('WebSocket', MockWebSocket);

function stubAuthenticatedFetch() {
  const fetchMock = vi.fn().mockImplementation((url: string) => {
    if (typeof url === 'string' && url.includes('/api/config')) {
      return Promise.resolve({
        ok: true,
        json: () => Promise.resolve({ system_prompt: 'System prompt', model: 'gpt-4' }),
      });
    }
    return Promise.resolve({
      ok: true,
      json: () => Promise.resolve([]),
    });
  });
  vi.stubGlobal('fetch', fetchMock);
  return fetchMock;
}

function fireWs(payload: Record<string, unknown>) {
  lastWs?.onmessage?.({ data: JSON.stringify(payload) });
}

describe('App Component', () => {
  beforeEach(() => {
    vi.restoreAllMocks();
    localStorage.clear();
    lastWs = null;
  });

  it('renders login screen when unauthenticated', async () => {
    render(<App />);
    expect(screen.getByText('SYNAPSE')).toBeInTheDocument();
    expect(screen.getByText(/Secure Access Link/i)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /request code in telegram/i })).toBeInTheDocument();
  });

  it('requests OTP and shows confirmation message', async () => {
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      json: () => Promise.resolve({ status: 'success' })
    });
    vi.stubGlobal('fetch', fetchMock);

    render(<App />);
    
    const requestButton = screen.getByRole('button', { name: /request code in telegram/i });
    fireEvent.click(requestButton);

    expect(screen.getByText(/sending code/i)).toBeInTheDocument();

    await waitFor(() => {
      expect(screen.getByText(/authorization code sent to your trusted telegram chat/i)).toBeInTheDocument();
    });

    expect(fetchMock).toHaveBeenCalledWith(expect.stringMatching(/\/api\/auth\/request-code$/), expect.any(Object));
  });

  it('shows request-code error body on non-2xx', async () => {
    const fetchMock = vi.fn().mockResolvedValue({
      ok: false,
      status: 400,
      json: () => Promise.resolve({
        status: 'error',
        message: 'TELEGRAM_CHAT_ID is not configured on backend.',
      }),
    });
    vi.stubGlobal('fetch', fetchMock);

    render(<App />);
    fireEvent.click(screen.getByRole('button', { name: /request code in telegram/i }));

    await waitFor(() => {
      expect(screen.getByText(/TELEGRAM_CHAT_ID is not configured on backend/i)).toBeInTheDocument();
    });
  });

  it('renders main application when authenticated', async () => {
    localStorage.setItem('jarvis_auth_token', 'mock_token');
    
    const fetchMock = vi.fn().mockImplementation((url) => {
      if (url.includes('/api/config')) {
        return Promise.resolve({
          ok: true,
          json: () => Promise.resolve({ system_prompt: 'System prompt', model: 'gpt-4' })
        });
      }
      return Promise.resolve({
        ok: true,
        json: () => Promise.resolve([])
      });
    });
    vi.stubGlobal('fetch', fetchMock);

    render(<App />);

    await waitFor(() => {
      expect(screen.getByText('Communication Link')).toBeInTheDocument();
    });

    const settingsBtn = screen.getByText('Settings');
    fireEvent.click(settingsBtn);

    await waitFor(() => {
      expect(screen.getByText('Core Parameters')).toBeInTheDocument();
    });
  });

  it('persists mic and voice (TTS) toggle states in localStorage', async () => {
    localStorage.setItem('jarvis_auth_token', 'mock_token');
    localStorage.setItem('jarvis_mic_enabled', 'true');
    localStorage.setItem('jarvis_tts_enabled', 'false');

    const fetchMock = vi.fn().mockImplementation(() =>
      Promise.resolve({
        ok: true,
        json: () => Promise.resolve([])
      })
    );
    vi.stubGlobal('fetch', fetchMock);

    render(<App />);

    await waitFor(() => {
      expect(screen.getByText('Communication Link')).toBeInTheDocument();
    });

    // Check that pre-set localStorage values were loaded into UI
    expect(screen.getByText(/mic on/i)).toBeInTheDocument();
    expect(screen.getByText(/voice off/i)).toBeInTheDocument();

    // Toggle voice on
    const voiceBtn = screen.getByRole('button', { name: /voice off/i });
    fireEvent.click(voiceBtn);

    expect(localStorage.getItem('jarvis_tts_enabled')).toBe('true');
  });

  it('does not paint orchestrator traces from another session into the open chat', async () => {
    localStorage.setItem('jarvis_auth_token', 'mock_token');
    stubAuthenticatedFetch();

    render(<App />);

    await waitFor(() => {
      expect(screen.getByText(/Greetings\./)).toBeInTheDocument();
    });
    await waitFor(() => {
      expect(typeof lastWs?.onmessage).toBe('function');
    });

    act(() => {
      fireWs({
        type: 'trace_update',
        session_id: 'task_ops_cron',
        trace: {
          agent: 'Orchestrator',
          action: 'Start',
          message: "Received query for 'ops_orchestrator': 'Execute scheduled task: System Prompt: Nightly Ops Digest'",
          status: 'success',
        },
      });
    });

    expect(
      screen.queryByText(/Execute scheduled task: System Prompt: Nightly Ops Digest/)
    ).not.toBeInTheDocument();

    act(() => {
      fireWs({
        type: 'trace_update',
        session_id: 'dashboard',
        trace: {
          agent: 'Orchestrator',
          action: 'Planning',
          message: 'Plan of 3 steps generated.',
          status: 'success',
        },
      });
    });

    expect(screen.getByText(/Plan of 3 steps generated/)).toBeInTheDocument();
  });

  it('re-emits approval_update as a window event', async () => {
    localStorage.setItem('jarvis_auth_token', 'mock_token');
    stubAuthenticatedFetch();
    const seen: Event[] = [];
    const onUpdate = (event: Event) => {
      seen.push(event);
    };
    window.addEventListener('approval_update', onUpdate);

    render(<App />);
    await waitFor(() => {
      expect(typeof lastWs?.onmessage).toBe('function');
    });

    act(() => {
      fireWs({ type: 'approval_update', id: 3, status: 'PENDING' });
    });

    expect(seen).toHaveLength(1);
    window.removeEventListener('approval_update', onUpdate);
  });

  it('refetches the approvals badge after Approve when the socket is down', async () => {
    localStorage.setItem('jarvis_auth_token', 'mock_token');
    let count = 1;
    const pending = [{
      id: 7,
      agent_id: 'chat42_sysops',
      agent_name: 'Sys Ops',
      action_name: 'execute_command',
      payload: '{}',
      description: 'run it',
      status: 'PENDING',
      created_at: '2026-10-29T00:00:00Z',
    }];
    vi.stubGlobal('fetch', vi.fn().mockImplementation((url: string) => {
      const path = String(url);
      if (path.includes('/approvals/count')) {
        return Promise.resolve({ ok: true, json: () => Promise.resolve({ count }) });
      }
      if (path.includes('/approvals/7/resolve')) {
        count = 0;
        return Promise.resolve({
          ok: true,
          json: () => Promise.resolve({ status: 'success', id: 7, decision: 'APPROVED' }),
        });
      }
      if (path.endsWith('/approvals/7')) {
        return Promise.resolve({ ok: true, json: () => Promise.resolve(pending[0]) });
      }
      if (path.includes('/approvals')) {
        return Promise.resolve({ ok: true, json: () => Promise.resolve(pending) });
      }
      return Promise.resolve({ ok: true, json: () => Promise.resolve([]) });
    }));

    render(<App />);
    expect(await screen.findByTestId('approvals-count')).toHaveTextContent('1');
    fireEvent.click(screen.getByRole('button', { name: /approvals/i }));
    fireEvent.click(await screen.findByRole('button', { name: /show evidence #7/i }));
    fireEvent.click(await screen.findByRole('button', { name: /^approve$/i }));
    await waitFor(() => {
      expect(screen.queryByTestId('approvals-count')).not.toBeInTheDocument();
    });
  });

  function verifyCodeCalls(fetchMock: ReturnType<typeof vi.fn>) {
    return fetchMock.mock.calls.filter(([url]) => String(url).includes('/api/auth/verify-code'));
  }

  function stubOtpFetch(status = 401) {
    return vi.fn().mockImplementation((url: string) => {
      if (String(url).includes('/api/auth/request-code')) {
        return Promise.resolve({
          ok: true,
          json: () => Promise.resolve({ status: 'success' }),
        });
      }
      if (String(url).includes('/api/auth/verify-code')) {
        return new Promise((resolve) => {
          setTimeout(() => {
            resolve({
              ok: false,
              status,
              json: () => Promise.resolve({
                detail: status === 429 ? 'Too many attempts' : 'Invalid or expired access code',
              }),
            });
          }, 20);
        });
      }
      return Promise.resolve({ ok: true, json: () => Promise.resolve({}) });
    });
  }

  async function requestOtpAndFill(code: string) {
    fireEvent.click(screen.getByRole('button', { name: /request code in telegram/i }));
    const input = await screen.findByPlaceholderText('0 0 0 0 0 0');
    fireEvent.change(input, { target: { value: code } });
    return input;
  }

  it('does not re-verify a failed OTP while the six-digit code is unchanged', async () => {
    const fetchMock = stubOtpFetch(401);
    vi.stubGlobal('fetch', fetchMock);

    const { unmount } = render(<App />);
    await requestOtpAndFill('000000');

    expect(await screen.findByText(/Invalid or expired access code/i)).toBeInTheDocument();

    await act(async () => {
      await new Promise((r) => setTimeout(r, 250));
    });

    expect(verifyCodeCalls(fetchMock)).toHaveLength(1);
    expect(screen.getByText(/Invalid or expired access code/i)).toBeInTheDocument();
    expect(screen.queryByText(/DECRYPTING OTP CODE/i)).not.toBeInTheDocument();
    unmount();
  });

  it('re-verifies once after the user edits a failed OTP back to six digits', async () => {
    const fetchMock = stubOtpFetch(401);
    vi.stubGlobal('fetch', fetchMock);

    const { unmount } = render(<App />);
    const input = await requestOtpAndFill('000000');
    await screen.findByText(/Invalid or expired access code/i);

    fireEvent.change(input, { target: { value: '00000' } });
    fireEvent.change(input, { target: { value: '000001' } });

    await act(async () => {
      await new Promise((r) => setTimeout(r, 250));
    });

    const calls = verifyCodeCalls(fetchMock);
    expect(calls).toHaveLength(2);
    expect(JSON.parse(String(calls[1][1]?.body)).code).toBe('000001');
    unmount();
  });

  it('retries a failed OTP when the form is submitted without changing the code', async () => {
    const fetchMock = stubOtpFetch(401);
    vi.stubGlobal('fetch', fetchMock);

    const { unmount } = render(<App />);
    const input = await requestOtpAndFill('000000');
    await screen.findByText(/Invalid or expired access code/i);

    fireEvent.submit(input.closest('form')!);

    await act(async () => {
      await new Promise((r) => setTimeout(r, 250));
    });

    expect(verifyCodeCalls(fetchMock)).toHaveLength(2);
    expect(screen.getByText(/Invalid or expired access code/i)).toBeInTheDocument();
    unmount();
  });

  it('returns to login when the socket closes with policy code 1008', async () => {
    localStorage.setItem('jarvis_auth_token', 'mock_token');
    stubAuthenticatedFetch();
    render(<App />);

    await waitFor(() => {
      expect(screen.getByText('Communication Link')).toBeInTheDocument();
    });
    await waitFor(() => {
      expect(typeof lastWs?.onclose).toBe('function');
    });

    act(() => {
      lastWs?.onclose?.({ code: 1008, reason: '' });
    });

    await waitFor(() => {
      expect(screen.getByText(/Secure Access Link/i)).toBeInTheDocument();
    });
    expect(localStorage.getItem('jarvis_auth_token')).toBeNull();
  });

  it('does not clear the session when the socket closes with try-again code 1013', async () => {
    localStorage.setItem('jarvis_auth_token', 'mock_token');
    stubAuthenticatedFetch();
    render(<App />);

    await waitFor(() => {
      expect(screen.getByText('Communication Link')).toBeInTheDocument();
    });
    await waitFor(() => {
      expect(typeof lastWs?.onclose).toBe('function');
    });

    act(() => {
      lastWs?.onclose?.({ code: 1013, reason: '' });
    });

    expect(screen.queryByText(/Secure Access Link/i)).not.toBeInTheDocument();
    expect(localStorage.getItem('jarvis_auth_token')).toBe('mock_token');
    expect(screen.getAllByText('Communication Link').length).toBeGreaterThan(0);
  });

  it('clears the generating HUD when the socket closes with try-again code 1013', async () => {
    localStorage.setItem('jarvis_auth_token', 'mock_token');
    stubAuthenticatedFetch();
    render(<App />);

    await waitFor(() => {
      expect(screen.getByText('Communication Link')).toBeInTheDocument();
    });
    await waitFor(() => {
      expect(typeof lastWs?.onclose).toBe('function');
    });

    const input = await screen.findByPlaceholderText(/Enter command or request for SYNAPSE/i);
    fireEvent.change(input, { target: { value: 'hello' } });
    const form = screen.getByRole('button', { name: /send/i }).closest('form');
    if (!form) throw new Error('Form not found');
    fireEvent.submit(form);

    expect(screen.getByText(/COGNITIVE COMPILING/i)).toBeInTheDocument();

    act(() => {
      lastWs?.onclose?.({ code: 1013, reason: '' });
    });

    await waitFor(() => {
      expect(screen.queryByText(/COGNITIVE COMPILING/i)).not.toBeInTheDocument();
    });
    expect(localStorage.getItem('jarvis_auth_token')).toBe('mock_token');
  });

  it('keeps the generating HUD and shows a notice on busy overflow', async () => {
    localStorage.setItem('jarvis_auth_token', 'mock_token');
    stubAuthenticatedFetch();
    render(<App />);

    await waitFor(() => {
      expect(screen.getByText('Communication Link')).toBeInTheDocument();
    });
    await waitFor(() => {
      expect(typeof lastWs?.onclose).toBe('function');
    });

    const input = await screen.findByPlaceholderText(/Enter command or request for SYNAPSE/i);
    fireEvent.change(input, { target: { value: 'hello' } });
    const form = screen.getByRole('button', { name: /send/i }).closest('form');
    if (!form) throw new Error('Form not found');
    fireEvent.submit(form);
    expect(screen.getByText(/COGNITIVE COMPILING/i)).toBeInTheDocument();

    act(() => {
      fireWs({ type: 'error', code: 'busy' });
    });

    expect(screen.getByText(/COGNITIVE COMPILING/i)).toBeInTheDocument();
    expect(screen.getByText(/Message not queued; chat is busy/i)).toBeInTheDocument();
  });
});
