"use client";

import React, { createContext, useContext, useState, useEffect, useCallback, useMemo, useRef } from "react";
import { getSupabase, isSupabaseConfigured } from "@/lib/supabase/client";


export interface AuthUser {
  id: string;
  username: string;
  email: string;
  role: string;
  is_2fa_enabled: boolean;
  must_change_password?: boolean;
  passkeys_count?: number;
  recovery_codes_remaining?: number;
}

export interface AuthSession {
  session_id: string;
  device_name?: string;
  ip_address?: string;
  last_active_at?: string;
  expires_at?: string;
}

export interface LoginResult {
  success: boolean;
  requiresEmailOTP?: boolean;
  requires2FA?: boolean;
  challengeId?: string;
  destination?: string;
  userId?: string;
  message?: string;
  error?: string;
  errorCode?: string;
  statusCode?: number;
  devOtp?: string;
  devMode?: boolean;
}

interface AuthContextType {
  user: AuthUser | null;
  session: AuthSession | null;
  isAuthenticated: boolean;
  isLoading: boolean;
  isLocked: boolean;
  mustChangePassword: boolean;
  isQuickFillAvailable: boolean;
  lockoutUntil: number | null;
  failedAttempts: number;
  login: (credentials: {
    username: string;
    password: string;
    totp_code?: string;
    remember_me?: boolean;
  }) => Promise<LoginResult>;
  verifyEmailOTP: (challengeId: string, otp: string, email?: string) => Promise<LoginResult>;
  resendEmailOTP: (challengeId: string) => Promise<{ success: boolean; message: string; challengeId?: string; destination?: string; cooldown_seconds?: number; error?: string; devOtp?: string; devMode?: boolean }>;
  sendLoginOTP: (emailOrUsername: string) => Promise<{ success: boolean; message: string; challengeId?: string; destination?: string; cooldown_seconds?: number; error?: string; devOtp?: string; devMode?: boolean }>;
  verify2FA: (challengeId: string, code: string) => Promise<LoginResult>;
  forgotPassword: (emailOrUsername: string) => Promise<{ success: boolean; message: string; challengeId?: string; destination?: string; error?: string }>;
  verifyResetOTP: (challengeId: string, otp: string) => Promise<{ success: boolean; resetToken?: string; message?: string; error?: string }>;
  resetPassword: (token: string, newPassword: string, confirmPassword: string) => Promise<{ success: boolean; message: string; error?: string }>;
  logout: () => Promise<void>;
  logoutAll: () => Promise<void>;
  changePassword: (currentPassword: string, newPassword: string, confirmPassword: string) => Promise<{ success: boolean; error?: string }>;
  lockTerminal: () => void;
  unlockTerminal: (password: string) => Promise<{ success: boolean; error?: string }>;
  checkSession: () => Promise<boolean>;
}

const AuthContext = createContext<AuthContextType | undefined>(undefined);

const LOCK_STORAGE_KEY = "algo_terminal_locked";
const FAILED_ATTEMPTS_KEY = "algo_auth_failed_attempts";
const LOCKOUT_UNTIL_KEY = "algo_auth_lockout_until";

// Max 5 failed attempts before a 30s lockout
const MAX_FAILED_ATTEMPTS = 5;
const LOCKOUT_DURATION_MS = 30_000;

/**
 * Returns current calendar date in local timezone as YYYY-MM-DD.
 * Avoids UTC timezone mismatch when enforcing daily trading day logins.
 */
export const getLocalCalendarDate = (): string => {
  const d = new Date();
  const year = d.getFullYear();
  const month = String(d.getMonth() + 1).padStart(2, "0");
  const day = String(d.getDate()).padStart(2, "0");
  return `${year}-${month}-${day}`;
};

// Safe helper to parse JSON from auth responses without throwing JSON parse syntax errors
async function safeParseAuthResponse(res: Response): Promise<{ ok: boolean; status: number; data: any }> {
  try {
    const text = await res.text();
    if (!text || !text.trim()) {
      return {
        ok: res.ok,
        status: res.status,
        data: {
          success: res.ok,
          message: res.ok ? "Success" : `Authentication server returned empty response (HTTP ${res.status}).`,
        },
      };
    }
    const data = JSON.parse(text);
    return { ok: res.ok, status: res.status, data };
  } catch {
    const fallbackMessage =
      res.status >= 500
        ? "Authentication service is temporarily unavailable. Please try again shortly."
        : `Authentication request failed (HTTP ${res.status}).`;
    return {
      ok: false,
      status: res.status,
      data: {
        success: false,
        status: "error",
        message: fallbackMessage,
        error: fallbackMessage,
      },
    };
  }
}

export function AuthProvider({ children }: { children: React.ReactNode }) {
  const [user, setUser] = useState<AuthUser | null>(null);
  const [session, setSession] = useState<AuthSession | null>(null);
  const [isAuthenticated, setIsAuthenticated] = useState<boolean>(false);
  const [isLoading, setIsLoading] = useState<boolean>(true);
  const [isLocked, setIsLocked] = useState<boolean>(false);
  const [failedAttempts, setFailedAttempts] = useState<number>(0);
  const [lockoutUntil, setLockoutUntil] = useState<number | null>(null);
  const loginTimestampRef = useRef<number>(0);


  // Quick fill is strictly permitted ONLY in development when NEXT_PUBLIC_AUTH_DEMO_MODE is true
  const isQuickFillAvailable =
    process.env.NODE_ENV === "development" &&
    process.env.NEXT_PUBLIC_AUTH_DEMO_MODE === "true";

  const clearSessionState = useCallback(() => {
    setUser(null);
    setSession(null);
    setIsAuthenticated(false);
    setIsLocked(false);
    try {
      sessionStorage.removeItem(LOCK_STORAGE_KEY);
      localStorage.removeItem("quantos_session_token");
      localStorage.removeItem("quantos_supabase_access_token");
      localStorage.removeItem("quantos_session_date");
      sessionStorage.removeItem("quantos_session_token");
      sessionStorage.removeItem("quantos_pending_email");
    } catch { }
  }, []);

  // Check active session against authoritative backend HttpOnly cookie or Bearer token
  const checkSession = useCallback(async (): Promise<boolean> => {
    try {
      const todayStr = getLocalCalendarDate();
      const headers: Record<string, string> = { Accept: "application/json" };
      try {
        const storedToken = localStorage.getItem("quantos_session_token") || sessionStorage.getItem("quantos_session_token") || localStorage.getItem("quantos_supabase_access_token");
        if (storedToken) {
          headers["Authorization"] = `Bearer ${storedToken}`;
        }
      } catch { }

      if (isSupabaseConfigured()) {
        try {
          const sb = getSupabase();
          if (sb) {
            const { data: sbData } = await sb.auth.getSession();
            if (sbData?.session?.access_token) {
              headers["Authorization"] = `Bearer ${sbData.session.access_token}`;
              try {
                localStorage.setItem("quantos_supabase_access_token", sbData.session.access_token);
              } catch { }
            }
          }
        } catch { }
      }


      const res = await fetch("/api/auth/me", {
        method: "GET",
        headers,
        credentials: "include",
      });

      if (res.ok) {
        const { ok, data } = await safeParseAuthResponse(res);
        if (ok && data?.status === "success" && data?.user) {
          setUser(data.user);
          setSession(data.session || null);
          setIsAuthenticated(true);

          if (data.session_token) {
            try {
              localStorage.setItem("quantos_session_token", data.session_token);
              localStorage.setItem("quantos_session_date", todayStr);
            } catch { }
          }

          // Restore terminal lock state if it was actively locked in this tab
          try {
            const wasLocked = sessionStorage.getItem(LOCK_STORAGE_KEY) === "true";
            if (wasLocked) setIsLocked(true);
          } catch { }

          return true;
        }
      }

      // Only wipe session if the server explicitly tells us the token is invalid/unauthorized (401/403).
      // Transient 500/502/503/504 or network blips must NOT dump the operator back to the login screen.
      if (res.status === 401 || res.status === 403) {
        clearSessionState();
      }
      return false;
    } catch {
      // Do not clear session on network failures or abort errors
      return false;
    } finally {
      setIsLoading(false);
    }
  }, [clearSessionState]);

  // Initial load & Global Auth Event Bus Listeners
  useEffect(() => {
    try {
      const storedLockout = sessionStorage.getItem(LOCKOUT_UNTIL_KEY);
      if (storedLockout) {
        const until = parseInt(storedLockout, 10);
        if (until > Date.now()) {
          setLockoutUntil(until);
        } else {
          sessionStorage.removeItem(LOCKOUT_UNTIL_KEY);
        }
      }
      const storedAttempts = sessionStorage.getItem(FAILED_ATTEMPTS_KEY);
      if (storedAttempts) {
        setFailedAttempts(parseInt(storedAttempts, 10));
      }
    } catch { }

    const handleAuthRestored = (e: any) => {
      const detail = e?.detail || {};
      if (detail.user) {
        setUser(detail.user);
        setSession(detail.session || null);
        setIsAuthenticated(true);
        setIsLoading(false);
      }
    };

    const handleAuthRequired = () => {
      // Grace period: within 15 seconds of explicit login, ignore background 401s
      if (Date.now() - loginTimestampRef.current < 15000) {
        console.warn("[AUTH] Suppressing auth_required during post-login initialization grace window.");
        return;
      }
      clearSessionState();
      setIsLoading(false);
    };

    window.addEventListener("quantos:auth_restored", handleAuthRestored);
    window.addEventListener("quantos:auth_required", handleAuthRequired);

    // Periodic & Tab-Focus Daily Session Guard:
    // Re-verify with authoritative backend instead of blindly nuking local session on string mismatch
    const verifyDailySessionStatus = () => {
      try {
        const storedDate = localStorage.getItem("quantos_session_date");
        const todayStr = getLocalCalendarDate();
        if (storedDate && storedDate !== todayStr) {
          checkSession();
        }
      } catch { }
    };


    // Supabase Auth State Change Listener (synchronizes tokens & handles sign-outs)
    let sbSubscription: { unsubscribe: () => void } | null = null;
    if (isSupabaseConfigured()) {
      try {
        const sb = getSupabase();
        if (sb) {
          const { data } = sb.auth.onAuthStateChange(async (event, session) => {
            if (event === "SIGNED_OUT") {
              clearSessionState();
            } else if (event === "TOKEN_REFRESHED" && session?.access_token) {
              try {
                localStorage.setItem("quantos_supabase_access_token", session.access_token);
              } catch { }
            }
          });
          sbSubscription = data?.subscription || null;
        }
      } catch { }
    }

    const intervalId = setInterval(verifyDailySessionStatus, 30000);
    const handleVisibilityChange = () => {
      if (document.visibilityState === "visible") {
        verifyDailySessionStatus();
      }
    };
    document.addEventListener("visibilitychange", handleVisibilityChange);

    checkSession();

    return () => {
      window.removeEventListener("quantos:auth_restored", handleAuthRestored);
      window.removeEventListener("quantos:auth_required", handleAuthRequired);
      clearInterval(intervalId);
      document.removeEventListener("visibilitychange", handleVisibilityChange);
      if (sbSubscription) {
        sbSubscription.unsubscribe();
      }
    };
  }, [checkSession, clearSessionState]);

  // Lockout countdown timer
  useEffect(() => {
    if (!lockoutUntil) return;

    const interval = setInterval(() => {
      if (Date.now() >= lockoutUntil) {
        setLockoutUntil(null);
        setFailedAttempts(0);
        try {
          sessionStorage.removeItem(LOCKOUT_UNTIL_KEY);
          sessionStorage.removeItem(FAILED_ATTEMPTS_KEY);
        } catch { }
      }
    }, 1000);

    return () => clearInterval(interval);
  }, [lockoutUntil]);

  // Handle Login
  const login = async (credentials: {
    username: string;
    password: string;
    totp_code?: string;
    remember_me?: boolean;
  }): Promise<LoginResult> => {
    if (lockoutUntil && Date.now() < lockoutUntil) {
      const remainingSec = Math.ceil((lockoutUntil - Date.now()) / 1000);
      return {
        success: false,
        error: `Anti-Brute Force active: Access locked for ${remainingSec} more seconds.`,
      };
    }

    try {
      const res = await fetch("/api/auth/login", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        credentials: "include",
        body: JSON.stringify({
          username: credentials.username.trim(),
          password: credentials.password,
          totp_code: credentials.totp_code?.trim(),
          device_name: typeof navigator !== "undefined" ? `${navigator.platform} Browser` : "Web Terminal",
        }),
      });

      const { ok, data } = await safeParseAuthResponse(res);

      if (res.status === 429) {
        const retryAfter = data.retry_after || 60;
        const until = Date.now() + retryAfter * 1000;
        setLockoutUntil(until);
        try {
          sessionStorage.setItem(LOCKOUT_UNTIL_KEY, until.toString());
        } catch { }
        return {
          success: false,
          error: data.message || "Too many failed attempts. Rate limit enforced.",
        };
      }

      // Check if Email OTP step is required
      if (
        data.status === "email_otp_required" ||
        data.status === "EMAIL_OTP_REQUIRED"
      ) {
        return {
          success: false,
          requiresEmailOTP: true,
          challengeId: data.challenge_id,
          destination: data.destination || data.email,
          userId: data.user_id,
          message: data.message || "Enter the 6-digit verification code sent to your email.",
          devOtp: data.dev_otp,
          devMode: data.dev_mode,
        };
      }

      // Check if 2FA step is required
      if (data.status === "requires_2fa" || data.status === "2fa_required") {
        return {
          success: false,
          requires2FA: true,
          challengeId: data.challenge_id,
          userId: data.user_id,
          message: data.message || "Two-factor authentication required.",
        };
      }

      if (res.ok && (data.status === "success" || data.success === true)) {
        setUser(data.user);
        setSession(data.session || null);
        setIsAuthenticated(true);
        setIsLocked(false);
        setFailedAttempts(0);
        setLockoutUntil(null);
        loginTimestampRef.current = Date.now();

        if (data.session_token) {
          try {
            const todayStr = getLocalCalendarDate();
            localStorage.setItem("quantos_session_token", data.session_token);
            localStorage.setItem("quantos_session_date", todayStr);
          } catch { }
        }
        try {
          sessionStorage.removeItem(LOCK_STORAGE_KEY);
          sessionStorage.removeItem(FAILED_ATTEMPTS_KEY);
          sessionStorage.removeItem(LOCKOUT_UNTIL_KEY);
        } catch { }

        return {
          success: true,
          message: data.message || "Authentication successful.",
        };
      }

      // Record failed attempt strictly on genuine credential rejection (401)
      if (res.status === 401) {
        const newAttempts = failedAttempts + 1;
        setFailedAttempts(newAttempts);
        try {
          sessionStorage.setItem(FAILED_ATTEMPTS_KEY, newAttempts.toString());
        } catch { }

        if (newAttempts >= MAX_FAILED_ATTEMPTS) {
          const until = Date.now() + LOCKOUT_DURATION_MS;
          setLockoutUntil(until);
          try {
            sessionStorage.setItem(LOCKOUT_UNTIL_KEY, until.toString());
          } catch { }
          return {
            success: false,
            error: `Maximum failed attempts reached (${MAX_FAILED_ATTEMPTS}/${MAX_FAILED_ATTEMPTS}). Terminal locked for 30s.`,
          };
        }

        return {
          success: false,
          error: data.message || "Invalid credentials or authentication failed.",
        };
      }

      // Handle other specific HTTP error statuses without penalizing the failed attempt counter
      if (res.status === 403) {
        return {
          success: false,
          error: data.message || "Account is inactive or access is forbidden.",
        };
      }

      if (res.status === 423) {
        return {
          success: false,
          error: data.message || "Account is locked. Please contact your administrator.",
        };
      }

      const serverMsg = data.error?.message || data.message || (res.status >= 500 ? "Authentication service temporarily unavailable." : "Authentication failed.");
      return {
        success: false,
        error: serverMsg,
      };
    } catch (err: any) {
      return {
        success: false,
        error: err?.message || "Connection error: Unable to reach authentication server.",
      };
    }
  };

  // Verify Email OTP
  const verifyEmailOTP = async (
    challengeId: string,
    otp: string,
    email?: string,
    isRecovery: boolean = false
  ): Promise<LoginResult> => {
    const isSupabaseChallenge = challengeId?.startsWith("sb_") || (!challengeId && isSupabaseConfigured());

    // 1. Supabase Auth Verification (if challenge was issued by Supabase or default Supabase mode)
    if (isSupabaseConfigured() && isSupabaseChallenge) {
      try {
        const sb = getSupabase();
        if (sb) {
          let targetEmail = email?.trim();
          if (!targetEmail) {
            try {
              targetEmail = sessionStorage.getItem("quantos_otp_destination_email") || sessionStorage.getItem("quantos_pending_email") || "";
            } catch { }
          }

          if (targetEmail) {
            let sbAccessToken = "";
            let sbVerificationError: any = null;

            // Check if Supabase client already holds a verified session from an earlier attempt
            try {
              const { data: existingSbSession } = await sb.auth.getSession();
              if (existingSbSession?.session?.access_token) {
                sbAccessToken = existingSbSession.session.access_token;
              }
            } catch { }

            // If no active session, perform the single-use OTP verification with Supabase
            if (!sbAccessToken && otp.trim()) {
              const { data: sbAuthData, error: sbError } = await sb.auth.verifyOtp({
                email: targetEmail,
                token: otp.trim(),
                type: "email",
              });

              if (!sbError && sbAuthData?.session?.access_token) {
                sbAccessToken = sbAuthData.session.access_token;
              } else if (sbError) {
                // If Supabase reports OTP expired/consumed, check if we previously persisted the verified token
                const cachedToken = typeof window !== "undefined" ? localStorage.getItem("quantos_supabase_access_token") : null;
                if (cachedToken) {
                  sbAccessToken = cachedToken;
                } else {
                  sbVerificationError = sbError;
                }
              }
            }

            if (sbAccessToken) {
              // Immediately persist the verified Supabase access token so the session isn't lost if exchange times out
              try {
                localStorage.setItem("quantos_supabase_access_token", sbAccessToken);
              } catch { }

              // Exchange Supabase token with Flask backend to obtain authoritative QUANT.OS session
              let res: Response | null = null;
              let parseRes: { ok: boolean; data: any } = { ok: false, data: null };

              // Retry up to 4 attempts with exponential delay to outlast backend cold-starts (Render free-tier)
              for (let attempt = 1; attempt <= 4; attempt++) {
                try {
                  res = await fetch("/api/auth/supabase/verify", {
                    method: "POST",
                    headers: {
                      "Content-Type": "application/json",
                      "Authorization": `Bearer ${sbAccessToken}`,
                    },
                    credentials: "include",
                    body: JSON.stringify({ access_token: sbAccessToken }),
                  });

                  parseRes = await safeParseAuthResponse(res);
                  if (res.ok && parseRes.data?.status === "success") {
                    break;
                  }
                  if (res.status !== 504 && res.status !== 503) {
                    // Definite non-transient error (e.g. 401, 403) — do not retry
                    break;
                  }
                } catch (fetchErr) {
                  console.warn(`[SUPABASE_VERIFY] Attempt ${attempt} failed:`, fetchErr);
                }
                if (attempt < 4) {
                  await new Promise((r) => setTimeout(r, 2000 * attempt));
                }
              }

              const { data } = parseRes;
              if (res && res.ok && data?.status === "success") {
                setUser(data.user);
                setSession(data.session || null);
                setIsAuthenticated(true);
                setIsLocked(false);
                setFailedAttempts(0);
                setLockoutUntil(null);
                loginTimestampRef.current = Date.now();

                try {
                  const todayStr = getLocalCalendarDate();
                  if (data.session_token) {
                    localStorage.setItem("quantos_session_token", data.session_token);
                  }
                  localStorage.setItem("quantos_session_date", todayStr);
                  sessionStorage.removeItem("quantos_otp_challenge_id");
                  sessionStorage.removeItem("quantos_otp_destination_email");
                  sessionStorage.removeItem("quantos_pending_email");
                  sessionStorage.removeItem(LOCK_STORAGE_KEY);
                  sessionStorage.removeItem(FAILED_ATTEMPTS_KEY);
                  sessionStorage.removeItem(LOCKOUT_UNTIL_KEY);
                } catch { }

                return {
                  success: true,
                  message: data.message || "Supabase authentication verified successfully.",
                };
              }

              // Upstream backend verification error
              const backendError = data?.message || data?.error?.message || "Trading engine is initializing. Please tap Verify again to enter the terminal.";
              const isTransientStatus = res?.status === 504 || res?.status === 503;
              return {
                success: false,
                error: backendError,
                message: backendError,
                statusCode: res ? res.status : 504,
                errorCode: isTransientStatus ? "GATEWAY_TIMEOUT" : (data?.error?.code || "BACKEND_ERROR"),
              };
            } else if (sbVerificationError) {
              console.warn(`[SUPABASE_OTP_ERROR] Supabase verification returned status=${(sbVerificationError as any)?.status || 403}: ${sbVerificationError.message}`);
              const isExpired = (sbVerificationError as any)?.code === "otp_expired" || sbVerificationError.message?.toLowerCase().includes("expired");
              const userFriendlyMsg = isExpired
                ? "Verification code has expired or is invalid. Please request a new code."
                : (sbVerificationError.message || "Invalid verification code.");
              return {
                success: false,
                error: userFriendlyMsg,
                message: userFriendlyMsg,
                statusCode: (sbVerificationError as any)?.status || 400,
                errorCode: (sbVerificationError as any)?.code || "INVALID_OTP",
              };
            }
          }
        }
      } catch (sbEx: any) {
        console.warn("[SUPABASE_OTP_EXCEPTION] Falling through to backend verification:", sbEx?.message);
      }
    }

    // 2. Authoritative Backend Email OTP Verification (Resend / Database OTP challenge)
    try {
      const res = await fetch("/api/auth/email-otp/verify", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          ...(isRecovery ? { "X-Auth-Recovery": "true" } : {}),
        },
        credentials: "include",
        body: JSON.stringify({
          challenge_id: challengeId,
          email: email?.trim() || undefined,
          otp: otp.trim(),
          recovery: isRecovery,
          device_name: typeof navigator !== "undefined" ? `${navigator.platform} Browser` : "Web Terminal",
        }),
      });

      const { ok, data } = await safeParseAuthResponse(res);
      if (res.ok && data.status === "success") {
        setUser(data.user);
        setSession(data.session || null);
        setIsAuthenticated(true);
        setIsLocked(false);
        setFailedAttempts(0);
        setLockoutUntil(null);
        loginTimestampRef.current = Date.now();

        if (data.session_token) {
          try {
            const todayStr = getLocalCalendarDate();
            localStorage.setItem("quantos_session_token", data.session_token);
            localStorage.setItem("quantos_session_date", todayStr);
          } catch { }
        }
        try {
          sessionStorage.removeItem(LOCK_STORAGE_KEY);
          sessionStorage.removeItem(FAILED_ATTEMPTS_KEY);
          sessionStorage.removeItem(LOCKOUT_UNTIL_KEY);
        } catch { }

        return {
          success: true,
          message: data.message || "Email verification successful.",
        };
      }

      // If upstream previously succeeded during a client/proxy timeout (504), automatically recover session
      if (!res.ok && data.error_code === "CHALLENGE_ALREADY_USED" && data.can_recover && !isRecovery) {
        return verifyEmailOTP(challengeId, otp, email, true);
      }

      const status = res.status;
      const errorCode = data.error_code || data.error?.code || (status === 504 ? "GATEWAY_TIMEOUT" : undefined);
      let errorMessage = data.message || data.error?.message || data.error;

      if (!errorMessage || status === 504 || errorCode === "GATEWAY_TIMEOUT") {
        if (status === 504 || errorCode === "GATEWAY_TIMEOUT") {
          errorMessage = "Verification request timed out. Please tap Verify again to continue.";
        } else if (status === 503 || errorCode === "SERVICE_UNAVAILABLE" || errorCode === "BACKEND_UNAVAILABLE") {
          errorMessage = "Authentication service is temporarily unavailable. Please try again shortly.";
        } else if (status === 429 || errorCode === "MAX_ATTEMPTS_EXCEEDED") {
          errorMessage = "Maximum verification attempts exceeded. Please request a new code.";
        } else if (errorCode === "SUPERSEDED_BY_NEWER_CODE") {
          errorMessage = "A newer verification code was requested. Please use the latest code sent to your email.";
        } else if (errorCode === "CHALLENGE_ALREADY_USED") {
          errorMessage = "This verification code has already been used. Please request a new code.";
        } else if (errorCode === "CHALLENGE_EXPIRED") {
          errorMessage = "Verification code has expired. Please request a new code.";
        } else if (status === 401 || errorCode === "INVALID_OTP") {
          errorMessage = "Incorrect verification code. Please check and try again.";
        } else {
          errorMessage = "Invalid or expired verification code.";
        }
      }

      return {
        success: false,
        error: errorMessage,
        errorCode,
        statusCode: status,
      };
    } catch (err: any) {
      return {
        success: false,
        error: err?.message || "Failed to reach authentication server.",
        errorCode: "NETWORK_ERROR",
        statusCode: 0,
      };
    }
  };

  // Resend Email OTP
  const resendEmailOTP = async (
    challengeId: string
  ): Promise<{ success: boolean; message: string; challengeId?: string; destination?: string; cooldown_seconds?: number; error?: string; devOtp?: string; devMode?: boolean }> => {
    // 1. Supabase Auth Resend (if Supabase is configured)
    if (isSupabaseConfigured()) {
      try {
        const sb = getSupabase();
        if (sb) {
          let targetEmail = "";
          try {
            targetEmail = sessionStorage.getItem("quantos_otp_destination_email") || sessionStorage.getItem("quantos_pending_email") || "";
          } catch { }

          if (!targetEmail) {
            return {
              success: false,
              message: "No email address found for resending code. Please restart login.",
              error: "NO_EMAIL",
              cooldown_seconds: 60,
            };
          }

          const { error } = await sb.auth.signInWithOtp({
            email: targetEmail,
            options: {
              shouldCreateUser: false,
            },
          });

          if (error) {
            return {
              success: false,
              message: error.message || "Failed to resend verification code.",
              error: error.message,
              cooldown_seconds: 60,
            };
          }

          return {
            success: true,
            message: `Verification code resent to ${targetEmail} via Supabase Auth.`,
            challengeId,
            destination: targetEmail,
            cooldown_seconds: 60,
          };
        }
      } catch (sbEx: any) {
        return {
          success: false,
          message: "Failed to resend Supabase verification code.",
          error: sbEx?.message,
          cooldown_seconds: 60,
        };
      }
    }

    // 2. Fallback to authoritative backend email OTP resend
    try {
      const res = await fetch("/api/auth/email-otp/resend", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ challenge_id: challengeId }),
      });

      const { ok, data } = await safeParseAuthResponse(res);
      if (res.ok && data.status === "success") {
        return {
          success: true,
          message: data.message || "Verification code resent.",
          challengeId: data.challenge_id || challengeId,
          destination: data.destination,
          cooldown_seconds: data.cooldown_seconds || 60,
          devOtp: data.dev_otp,
          devMode: data.dev_mode,
        };
      }
      return {
        success: false,
        message: data.message || "Failed to resend code.",
        error: data.message,
        cooldown_seconds: data.cooldown_seconds || 60,
      };
    } catch (err: any) {
      return {
        success: false,
        message: "Network error while requesting code resend.",
        error: err?.message,
      };
    }
  };

  // Request / Send Login OTP to registered email (Passwordless login)
  const sendLoginOTP = async (
    emailOrUsername: string
  ): Promise<{
    success: boolean;
    message: string;
    challengeId?: string;
    destination?: string;
    cooldown_seconds?: number;
    error?: string;
    devOtp?: string;
    devMode?: boolean;
  }> => {
    // 1. Supabase Auth Email OTP (if Supabase is configured)
    if (isSupabaseConfigured()) {
      try {
        const sb = getSupabase();
        if (sb) {
          const email = emailOrUsername.trim();
          try {
            sessionStorage.setItem("quantos_otp_destination_email", email);
            sessionStorage.setItem("quantos_pending_email", email);
          } catch { }

          const { error } = await sb.auth.signInWithOtp({
            email,
            options: {
              shouldCreateUser: false,
            },
          });

          if (error) {
            console.warn(`[SUPABASE_DISPATCH_NOTICE] Supabase OTP send notice: ${error.message}. Falling through to backend email dispatch.`);
          } else {
            const challengeId = `sb_${Date.now()}`;
            try {
              sessionStorage.setItem("quantos_otp_challenge_id", challengeId);
            } catch { }

            return {
              success: true,
              message: `A 6-digit verification code was dispatched to ${email} via Supabase Auth.`,
              challengeId,
              destination: email,
              cooldown_seconds: 60,
            };
          }
        }
      } catch (sbEx: any) {
        console.warn("[SUPABASE_DISPATCH_EXCEPTION] Falling through to backend email dispatch:", sbEx?.message);
      }
    }

    // 2. Authoritative Backend Email OTP Dispatch (Resend Email Service)
    try {
      const res = await fetch("/api/auth/send-otp", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ email: emailOrUsername.trim() }),
      });

      const { ok, data } = await safeParseAuthResponse(res);
      const requestId =
        data.request_id || data.requestId || data.error?.requestId;
      const errorMessage =
        data.message ||
        data.error?.message ||
        (typeof data.error === "string" ? data.error : null) ||
        data.detail ||
        (!res.ok && res.status ? `Authentication server unavailable (${res.status} ${res.statusText || ""}). Please ensure the Quant.OS backend is running.` : "Failed to send verification code.");
      const diagnosticMessage =
        !res.ok && requestId
          ? `${errorMessage} (Request ID: ${requestId})`
          : errorMessage;

      if (res.ok && (data.status === "success" || data.success === true)) {
        return {
          success: true,
          message: data.message || `Verification code sent to ${data.destination || emailOrUsername}.`,
          challengeId: data.challenge_id,
          destination: data.destination,
          cooldown_seconds: data.cooldown_seconds || 60,
          devOtp: data.dev_otp,
          devMode: data.dev_mode,
        };
      }
      return {
        success: false,
        message: diagnosticMessage,
        error: diagnosticMessage,
        cooldown_seconds: data.cooldown_seconds || 60,
      };
    } catch (err: any) {
      const isSyntaxErr = err?.message?.includes("JSON") || err?.name === "SyntaxError";
      return {
        success: false,
        message: "Network error while requesting verification code.",
        error: isSyntaxErr
          ? "Authentication service is temporarily unavailable. Please try again shortly."
          : (err?.message || "Authentication service is temporarily unavailable."),
      };
    }
  };

  // Verify 2FA via challenge
  const verify2FA = async (
    challengeId: string,
    code: string
  ): Promise<LoginResult> => {
    try {
      const res = await fetch("/api/auth/2fa/verify", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        credentials: "include",
        body: JSON.stringify({
          challenge_id: challengeId,
          code: code.trim(),
        }),
      });

      const { ok, data } = await safeParseAuthResponse(res);
      if (res.ok && data.status === "success") {
        setUser(data.user);
        setSession(data.session || null);
        setIsAuthenticated(true);
        setIsLocked(false);
        setFailedAttempts(0);
        setLockoutUntil(null);
        if (data.session_token) {
          try {
            const todayStr = getLocalCalendarDate();
            localStorage.setItem("quantos_session_token", data.session_token);
            localStorage.setItem("quantos_session_date", todayStr);
          } catch { }
        }
        try {
          sessionStorage.removeItem(LOCK_STORAGE_KEY);
          sessionStorage.removeItem(FAILED_ATTEMPTS_KEY);
          sessionStorage.removeItem(LOCKOUT_UNTIL_KEY);
        } catch { }

        return {
          success: true,
          message: data.message || "Two-factor authentication successful.",
        };
      }

      return {
        success: false,
        error: data.message || "Invalid two-factor authentication code or recovery code.",
      };
    } catch (err: any) {
      return {
        success: false,
        error: err?.message || "Failed to connect to authentication server for 2FA.",
      };
    }
  };

  // Request Password Reset Link
  const forgotPassword = async (
    emailOrUsername: string
  ): Promise<{ success: boolean; message: string; challengeId?: string; destination?: string; error?: string }> => {
    try {
      const res = await fetch("/api/auth/password/forgot", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ email: emailOrUsername.trim() }),
      });

      const { ok, data } = await safeParseAuthResponse(res);
      return {
        success: res.ok && data.status === "success",
        message: data.message || "If that account exists, password recovery instructions have been dispatched.",
        challengeId: data.challenge_id,
        destination: data.destination,
        error: res.ok ? undefined : data.message,
      };
    } catch (err: any) {
      return {
        success: false,
        message: "Failed to communicate with authentication server.",
        error: err?.message,
      };
    }
  };

  // Verify Reset OTP
  const verifyResetOTP = async (
    challengeId: string,
    otp: string
  ): Promise<{ success: boolean; resetToken?: string; message?: string; error?: string }> => {
    try {
      const res = await fetch("/api/auth/password/verify-reset-otp", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          challenge_id: challengeId,
          otp: otp.trim(),
        }),
      });

      const { ok, data } = await safeParseAuthResponse(res);
      if (res.ok && data.status === "success" && data.reset_token) {
        return {
          success: true,
          resetToken: data.reset_token,
          message: data.message || "Code verified successfully.",
        };
      }
      return {
        success: false,
        error: data.message || "Invalid or expired verification code.",
      };
    } catch (err: any) {
      return {
        success: false,
        error: err?.message || "Failed to communicate with authentication server.",
      };
    }
  };

  // Reset Password via Token
  const resetPassword = async (
    token: string,
    newPassword: string,
    confirmPassword: string
  ): Promise<{ success: boolean; message: string; error?: string }> => {
    try {
      const res = await fetch("/api/auth/password/reset", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          token: token.trim(),
          new_password: newPassword,
          confirm_password: confirmPassword,
        }),
      });

      const { ok, data } = await safeParseAuthResponse(res);
      return {
        success: res.ok && data.status === "success",
        message: data.message || (res.ok ? "Password reset successful." : "Password reset failed."),
        error: res.ok ? undefined : data.message,
      };
    } catch (err: any) {
      return {
        success: false,
        message: "Failed to communicate with authentication server.",
        error: err?.message,
      };
    }
  };

  // Change Password
  const changePassword = async (
    currentPassword: string,
    newPassword: string,
    confirmPassword: string
  ): Promise<{ success: boolean; error?: string }> => {
    try {
      const res = await fetch("/api/auth/change-password", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        credentials: "include",
        body: JSON.stringify({
          current_password: currentPassword,
          new_password: newPassword,
          confirm_password: confirmPassword,
        }),
      });

      const { ok, data } = await safeParseAuthResponse(res);
      if (res.ok && data.status === "success") {
        if (user) {
          setUser({ ...user, must_change_password: false });
        }
        return { success: true };
      }

      return {
        success: false,
        error: data.message || "Password change failed.",
      };
    } catch (err: any) {
      return {
        success: false,
        error: err?.message || "Network error while updating password.",
      };
    }
  };

  // Handle Logout
  const logout = async (): Promise<void> => {
    try {
      if (isSupabaseConfigured()) {
        try {
          const sb = getSupabase();
          if (sb) await sb.auth.signOut();
        } catch { }
      }
      try {
        localStorage.removeItem("quantos_session_token");
        localStorage.removeItem("quantos_supabase_access_token");
        localStorage.removeItem("quantos_session_date");
        sessionStorage.removeItem("quantos_session_token");
        sessionStorage.removeItem("quantos_pending_email");
      } catch { }
      await fetch("/api/auth/logout", {
        method: "POST",
        headers: { Accept: "application/json", "X-Unauthenticated": "true" },
        credentials: "include",
      });
    } catch {
      // Best effort backend notification
    } finally {
      clearSessionState();
    }
  };

  // Revoke All Sessions
  const logoutAll = async (): Promise<void> => {
    try {
      if (isSupabaseConfigured()) {
        try {
          const sb = getSupabase();
          if (sb) await sb.auth.signOut();
        } catch { }
      }
      try {
        localStorage.removeItem("quantos_session_token");
        localStorage.removeItem("quantos_supabase_access_token");
        localStorage.removeItem("quantos_session_date");
        sessionStorage.removeItem("quantos_session_token");
        sessionStorage.removeItem("quantos_pending_email");
      } catch { }
      await fetch("/api/auth/logout-all", {
        method: "POST",
        headers: { Accept: "application/json", "X-Unauthenticated": "true" },
        credentials: "include",
      });
    } catch {
      // Best effort
    } finally {
      clearSessionState();
    }
  };

  // Lock Terminal (Screen Lock without ending session)
  const lockTerminal = () => {
    setIsLocked(true);
    try {
      sessionStorage.setItem(LOCK_STORAGE_KEY, "true");
    } catch { }
  };

  // Unlock Terminal with Password
  const unlockTerminal = async (password: string): Promise<{ success: boolean; error?: string }> => {
    if (!password) {
      return { success: false, error: "Password cannot be empty." };
    }

    try {
      const res = await fetch("/api/auth/unlock", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        credentials: "include",
        body: JSON.stringify({ password }),
      });

      const { ok, data } = await safeParseAuthResponse(res);
      if (res.ok && data.status === "success") {
        setIsLocked(false);
        try {
          sessionStorage.removeItem(LOCK_STORAGE_KEY);
        } catch { }
        return { success: true };
      }

      return {
        success: false,
        error: data.message || "Invalid unlock password.",
      };
    } catch (err: any) {
      return {
        success: false,
        error: err?.message || "Verification request failed.",
      };
    }
  };

  const mustChangePassword = Boolean(user?.must_change_password);

  const value: AuthContextType = useMemo(
    () => ({
      user,
      session,
      isAuthenticated,
      isLoading,
      isLocked,
      mustChangePassword,
      isQuickFillAvailable,
      lockoutUntil,
      failedAttempts,
      login,
      verifyEmailOTP,
      resendEmailOTP,
      sendLoginOTP,
      verify2FA,
      forgotPassword,
      verifyResetOTP,
      resetPassword,
      logout,
      logoutAll,
      changePassword,
      lockTerminal,
      unlockTerminal,
      checkSession,
    }),
    [
      user,
      session,
      isAuthenticated,
      isLoading,
      isLocked,
      mustChangePassword,
      isQuickFillAvailable,
      lockoutUntil,
      failedAttempts,
      login,
      verifyEmailOTP,
      resendEmailOTP,
      sendLoginOTP,
      verify2FA,
      forgotPassword,
      verifyResetOTP,
      resetPassword,
      logout,
      logoutAll,
      changePassword,
      lockTerminal,
      unlockTerminal,
      checkSession,
    ]
  );

  return (
    <AuthContext.Provider value={value}>
      {children}
    </AuthContext.Provider>
  );
}

export function useAuth(): AuthContextType {
  const context = useContext(AuthContext);
  if (!context) {
    throw new Error("useAuth must be used within an AuthProvider");
  }
  return context;
}

