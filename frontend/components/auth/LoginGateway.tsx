"use client";

import React, { useState, useEffect, useRef, useCallback } from "react";
import { useAuth } from "@/context/AuthContext";
import {
  Shield,
  ShieldCheck,
  Lock,
  KeyRound,
  Eye,
  EyeOff,
  User,
  Sparkles,
  AlertTriangle,
  ArrowRight,
  CheckCircle2,
  RefreshCw,
  Cpu,
  Check,
  Zap,
  Mail,
  RotateCw,
} from "lucide-react";

interface PasswordCriteria {
  minLength: boolean;
  hasUpper: boolean;
  hasLower: boolean;
  hasNumber: boolean;
  hasSpecial: boolean;
}

export function LoginGateway() {
  const {
    login,
    verifyEmailOTP,
    resendEmailOTP,
    sendLoginOTP,
    verify2FA,
    lockoutUntil,
    failedAttempts,
    isQuickFillAvailable,
  } = useAuth();

  // Mode Selection: Instant Email OTP vs Password + OTP
  const [loginMode, setLoginMode] = useState<"instant_otp" | "password">("instant_otp");
  const [emailInput, setEmailInput] = useState<string>("ashishparadkar1999@gmail.com");

  // Primary Credentials Form State
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [showPassword, setShowPassword] = useState(false);
  const [rememberMe, setRememberMe] = useState(true);
  const [isCapsOn, setIsCapsOn] = useState(false);

  // Email OTP / 2FA State
  const [authStep, setAuthStep] = useState<"credentials" | "email_otp" | "totp">("credentials");
  const [challengeId, setChallengeId] = useState<string | null>(null);
  const [destinationEmail, setDestinationEmail] = useState<string>("");
  const [otpDigits, setOtpDigits] = useState<string[]>(Array(6).fill(""));
  const [useRecoveryCode, setUseRecoveryCode] = useState(false);
  const [recoveryCode, setRecoveryCode] = useState("");
  const [devOtp, setDevOtp] = useState<string | null>(null);
  const [devOtpFlash, setDevOtpFlash] = useState(false);

  // Resend OTP Cooldown Timer (Seconds)
  const [resendCooldown, setResendCooldown] = useState<number>(0);
  const [isResending, setIsResending] = useState<boolean>(false);

  // UX Feedback
  const [errorMessageRaw, setErrorMessageRaw] = useState<string | null>(null);
  const setErrorMessage = useCallback((msg: string | null) => {
    if (!msg) {
      setErrorMessageRaw(null);
      return;
    }
    if (
      msg.includes("Unexpected token") ||
      msg.includes("not valid JSON") ||
      msg.includes("JSON.parse") ||
      msg.includes("is not valid JSON") ||
      msg.includes("SyntaxError")
    ) {
      setErrorMessageRaw("Authentication service is temporarily unavailable. Please try again shortly.");
      return;
    }
    if (
      msg.includes("An error occurred") ||
      msg.includes("UPSTREAM_HTTP_") ||
      msg.includes("Bad Gateway") ||
      msg.includes("Service Unavailable") ||
      msg.includes("502") ||
      msg.includes("503")
    ) {
      setErrorMessageRaw("Quant.OS backend service is waking up. Please wait 10 seconds and try again.");
      return;
    }
    if (msg.includes("<html") || msg.includes("<!DOCTYPE") || msg.includes("<body")) {
      setErrorMessageRaw("Authentication service returned an unexpected response. Please try again shortly.");
      return;
    }
    setErrorMessageRaw(msg);
  }, []);
  const errorMessage = errorMessageRaw;
  const [successMessage, setSuccessMessage] = useState<string | null>(null);
  const [isSubmitting, setIsSubmitting] = useState(false);

  // Input Refs for 6-digit auto-advance
  const digitInputRefs = useRef<(HTMLInputElement | null)[]>([]);

  // Lockout remaining seconds
  const [lockoutSec, setLockoutSec] = useState<number>(0);

  useEffect(() => {
    if (!lockoutUntil) {
      setLockoutSec(0);
      return;
    }
    const updateCountdown = () => {
      const remaining = Math.max(0, Math.ceil((lockoutUntil - Date.now()) / 1000));
      setLockoutSec(remaining);
    };
    updateCountdown();
    const interval = setInterval(updateCountdown, 1000);
    return () => clearInterval(interval);
  }, [lockoutUntil]);

  // Resend cooldown timer
  useEffect(() => {
    if (resendCooldown <= 0) return;
    const interval = setInterval(() => {
      setResendCooldown((prev) => (prev > 0 ? prev - 1 : 0));
    }, 1000);
    return () => clearInterval(interval);
  }, [resendCooldown]);

  // Restore persisted OTP session on page refresh
  useEffect(() => {
    try {
      if (typeof window !== "undefined") {
        const savedChallengeId = sessionStorage.getItem("quantos_otp_challenge_id");
        const savedEmail = sessionStorage.getItem("quantos_otp_destination_email");
        if (savedChallengeId) {
          setChallengeId(savedChallengeId);
          if (savedEmail) {
            setDestinationEmail(savedEmail);
            setEmailInput(savedEmail);
          }
          setAuthStep("email_otp");
        }
      }
    } catch {}
  }, []);

  // Pre-warm Render backend on login screen mount so cold starts wake up before user submits OTP
  useEffect(() => {
    try {
      fetch("/api/health/live", { cache: "no-store" }).catch(() => {});
    } catch {}
  }, []);

  // Evaluate Password Strength
  const evaluatePassword = (pwd: string): { score: number; label: string; color: string; criteria: PasswordCriteria } => {
    const criteria: PasswordCriteria = {
      minLength: pwd.length >= 10,
      hasUpper: /[A-Z]/.test(pwd),
      hasLower: /[a-z]/.test(pwd),
      hasNumber: /[0-9]/.test(pwd),
      hasSpecial: /[^A-Za-z0-9]/.test(pwd),
    };

    let passedCount = 0;
    if (criteria.minLength) passedCount++;
    if (criteria.hasUpper) passedCount++;
    if (criteria.hasLower) passedCount++;
    if (criteria.hasNumber) passedCount++;
    if (criteria.hasSpecial) passedCount++;

    if (pwd.length === 0) {
      return { score: 0, label: "Enter Password", color: "bg-slate-700", criteria };
    }
    if (passedCount <= 2) {
      return { score: 25, label: "Weak", color: "bg-rose-500", criteria };
    }
    if (passedCount === 3) {
      return { score: 50, label: "Fair", color: "bg-amber-500", criteria };
    }
    if (passedCount === 4) {
      return { score: 75, label: "Strong", color: "bg-cyan-400", criteria };
    }
    return { score: 100, label: "Institutional Grade", color: "bg-emerald-400", criteria };
  };

  const strength = evaluatePassword(password);

  // Detect Caps Lock
  const handleKeyUp = (e: React.KeyboardEvent<HTMLInputElement>) => {
    if (e.getModifierState) {
      setIsCapsOn(e.getModifierState("CapsLock"));
    }
  };

  // Operator Quick-Fill strictly active in development mode
  const handleQuickFill = () => {
    if (process.env.NODE_ENV !== "development") return;
    setUsername("admin");
    setPassword("AlgoTrading@2026!");
    setErrorMessage(null);
  };

  // Submit Request for Instant Email OTP
  const handleSendInstantOTP = async (e?: React.FormEvent) => {
    if (e) e.preventDefault();
    setErrorMessage(null);
    setSuccessMessage(null);

    const target = emailInput.trim();
    if (!target) {
      setErrorMessage("Please enter your registered email address or username.");
      return;
    }

    if (resendCooldown > 0) {
      setErrorMessage(`Please wait ${resendCooldown}s before requesting a new code.`);
      return;
    }

    setIsSubmitting(true);
    // Eagerly pre-warm backend while user is waiting for and reading their email code
    try {
      fetch("/api/health/live", { cache: "no-store" }).catch(() => {});
    } catch {}
    try {
      const res = await sendLoginOTP(target);
      if (res.success) {
        setAuthStep("email_otp");
        if (res.challengeId) {
          setChallengeId(res.challengeId);
          try {
            sessionStorage.setItem("quantos_otp_challenge_id", res.challengeId);
          } catch {}
        }
        const dest = res.destination || target;
        if (dest) {
          setDestinationEmail(dest);
          try {
            sessionStorage.setItem("quantos_otp_destination_email", dest);
          } catch {}
        }
        if (res.devOtp) setDevOtp(res.devOtp);
        setResendCooldown(res.cooldown_seconds || 60);
        setOtpDigits(res.devOtp && res.devOtp.length === 8 ? Array(8).fill("") : Array(6).fill(""));
        setSuccessMessage(res.message || `A verification code was sent to ${res.destination || target}.`);
        setTimeout(() => {
          digitInputRefs.current[0]?.focus();
        }, 200);
      } else {
        setErrorMessage(res.error || res.message || "Failed to dispatch verification code.");
        if (res.cooldown_seconds) setResendCooldown(res.cooldown_seconds);
      }
    } finally {
      setIsSubmitting(false);
    }
  };

  // Submit Primary Credentials (Step 1)
  const handleSubmitCredentials = async (e: React.FormEvent) => {
    e.preventDefault();
    setErrorMessage(null);
    setSuccessMessage(null);

    if (!username.trim() || !password) {
      setErrorMessage("Please enter both username and password.");
      return;
    }

    if (lockoutSec > 0) {
      setErrorMessage(`Anti-Brute Force active: Terminal locked for ${lockoutSec}s.`);
      return;
    }

    setIsSubmitting(true);
    try {
      const res = await login({
        username,
        password,
        remember_me: rememberMe,
      });

      if (res.requiresEmailOTP) {
        setAuthStep("email_otp");
        if (res.challengeId) {
          setChallengeId(res.challengeId);
          try {
            sessionStorage.setItem("quantos_otp_challenge_id", res.challengeId);
          } catch {}
        }
        if (res.destination) {
          setDestinationEmail(res.destination);
          try {
            sessionStorage.setItem("quantos_otp_destination_email", res.destination);
          } catch {}
        }
        if (res.devOtp) setDevOtp(res.devOtp);
        setResendCooldown(60);
        setOtpDigits(res.devOtp && res.devOtp.length === 8 ? Array(8).fill("") : Array(6).fill(""));
        setSuccessMessage(`A verification code was sent to ${res.destination || "your registered email"}.`);
        setTimeout(() => {
          digitInputRefs.current[0]?.focus();
        }, 200);
      } else if (res.requires2FA) {
        setAuthStep("totp");
        if (res.challengeId) setChallengeId(res.challengeId);
        setOtpDigits(Array(6).fill(""));
        setSuccessMessage("Credentials verified. Please complete Two-Factor Authentication.");
        setTimeout(() => {
          digitInputRefs.current[0]?.focus();
        }, 200);
      } else if (!res.success) {
        setErrorMessage(res.error || "Invalid credentials or authentication failed.");
      } else {
        setSuccessMessage("Authorization granted. Initializing terminal session...");
      }
    } finally {
      setIsSubmitting(false);
    }
  };

  // Submit Email OTP
  const submitEmailOTP = useCallback(async (codeToSubmit?: string) => {
    if (isSubmitting) return;
    setErrorMessage(null);
    setSuccessMessage(null);

    const otpCode = (codeToSubmit || otpDigits.join("")).trim();
    if (!otpCode || (otpCode.length !== 6 && otpCode.length !== 8)) {
      setErrorMessage("Please enter the complete verification code (6 or 8 digits).");
      return;
    }

    let activeChallengeId = challengeId;
    let activeEmail = destinationEmail || emailInput;
    if (typeof window !== "undefined") {
      try {
        if (!activeChallengeId) {
          activeChallengeId = sessionStorage.getItem("quantos_otp_challenge_id");
        }
        if (!activeEmail) {
          activeEmail = sessionStorage.getItem("quantos_otp_destination_email") || "";
        }
      } catch {}
    }

    if (!activeChallengeId && !activeEmail) {
      setErrorMessage("Session challenge expired. Please restart login.");
      setAuthStep("credentials");
      return;
    }

    setIsSubmitting(true);
    try {
      const res = await verifyEmailOTP(activeChallengeId || "", otpCode, activeEmail || undefined);
      if (!res.success) {
        setErrorMessage(res.error || "Invalid or expired verification code.");
        // Do not wipe digits on transient network or gateway timeouts, allowing seamless re-attempt
        const isTransient =
          res.statusCode === 504 ||
          res.statusCode === 503 ||
          res.statusCode === 502 ||
          res.errorCode === "GATEWAY_TIMEOUT" ||
          res.errorCode === "NETWORK_ERROR" ||
          res.error?.toLowerCase().includes("timed out") ||
          res.error?.toLowerCase().includes("initializing") ||
          res.error?.toLowerCase().includes("reconnecting");

        if (!isTransient) {
          setOtpDigits(["", "", "", "", "", ""]);
          digitInputRefs.current[0]?.focus();
        }
      } else {
        try {
          sessionStorage.removeItem("quantos_otp_challenge_id");
          sessionStorage.removeItem("quantos_otp_destination_email");
        } catch {}
        setSuccessMessage("Email verified successfully! Entering terminal...");
        setTimeout(() => {
          if (typeof window !== "undefined") {
            window.location.reload();
          }
        }, 600);
      }
    } finally {
      setIsSubmitting(false);
    }
  }, [challengeId, destinationEmail, emailInput, isSubmitting, otpDigits, setErrorMessage, verifyEmailOTP]);

  // Handle Resend OTP
  const handleResendOTP = async () => {
    if (resendCooldown > 0 || isResending) return;
    setIsResending(true);
    setErrorMessage(null);
    setSuccessMessage(null);

    try {
      let res;
      if (challengeId) {
        res = await resendEmailOTP(challengeId);
      } else if (destinationEmail || emailInput) {
        res = await sendLoginOTP(destinationEmail || emailInput);
      }
      if (res && res.success) {
        if (res.challengeId) {
          setChallengeId(res.challengeId);
          try {
            sessionStorage.setItem("quantos_otp_challenge_id", res.challengeId);
          } catch {}
        }
        if (res.destination) {
          setDestinationEmail(res.destination);
          try {
            sessionStorage.setItem("quantos_otp_destination_email", res.destination);
          } catch {}
        }
        if (res.devOtp) {
          // Clear first so React always triggers re-render + flash even if same code
          setDevOtp(null);
          setTimeout(() => {
            setDevOtp(res.devOtp!);
            setDevOtpFlash(true);
            setTimeout(() => setDevOtpFlash(false), 1200);
          }, 50);
        }
        setResendCooldown(res.cooldown_seconds || 60);
        setSuccessMessage(`A fresh verification code has been dispatched to ${res.destination || destinationEmail || "your email"}.`);
        setOtpDigits(["", "", "", "", "", ""]);
        digitInputRefs.current[0]?.focus();
      } else {
        setErrorMessage(res?.error || res?.message || "Failed to resend verification code. Please wait and try again.");
        if (res?.cooldown_seconds) setResendCooldown(res.cooldown_seconds);
      }
    } finally {
      setIsResending(false);
    }
  };

  // Handle Flexible OTP Input Navigation (6 to 8 digits)
  const handleDigitChange = (index: number, val: string) => {
    const char = val.slice(-1);
    if (char && !/[0-9]/.test(char)) return;

    const newDigits = [...otpDigits];
    newDigits[index] = char;
    setOtpDigits(newDigits);

    // Auto-advance to next box
    if (char && index < otpDigits.length - 1) {
      digitInputRefs.current[index + 1]?.focus();
    }

    // Auto-submit when all digits entered
    if (char && index === otpDigits.length - 1 && newDigits.every((d) => d !== "")) {
      const fullCode = newDigits.join("");
      if (authStep === "email_otp") {
        submitEmailOTP(fullCode);
      } else if (authStep === "totp") {
        submitTOTP(fullCode);
      }
    }
  };

  const handleDigitKeyDown = (index: number, e: React.KeyboardEvent<HTMLInputElement>) => {
    if (e.key === "Backspace" && !otpDigits[index] && index > 0) {
      digitInputRefs.current[index - 1]?.focus();
    }
  };

  const handleDigitPaste = (e: React.ClipboardEvent) => {
    e.preventDefault();
    const pasted = e.clipboardData.getData("text").trim();
    if (/^[0-9]{6,8}$/.test(pasted)) {
      const chars = pasted.split("");
      setOtpDigits(chars);
      setTimeout(() => {
        digitInputRefs.current[chars.length - 1]?.focus();
      }, 50);
      if (authStep === "email_otp") {
        submitEmailOTP(pasted);
      } else if (authStep === "totp") {
        submitTOTP(pasted);
      }
    } else if (pasted.length >= 8 && authStep === "totp") {
      setUseRecoveryCode(true);
      setRecoveryCode(pasted);
    }
  };

  // Submit Authenticator TOTP
  const submitTOTP = async (codeToSubmit?: string) => {
    setErrorMessage(null);
    setSuccessMessage(null);

    const code = codeToSubmit || (useRecoveryCode ? recoveryCode.trim() : otpDigits.join(""));
    if (!code) {
      setErrorMessage("Please enter your 6-digit TOTP code or one-time recovery code.");
      return;
    }

    setIsSubmitting(true);
    try {
      let res;
      if (challengeId) {
        res = await verify2FA(challengeId, code);
      } else {
        res = await login({
          username,
          password,
          totp_code: code,
          remember_me: rememberMe,
        });
      }

      if (!res.success) {
        setErrorMessage(res.error || "Invalid 2FA code or recovery code.");
        setOtpDigits(["", "", "", "", "", ""]);
        digitInputRefs.current[0]?.focus();
      } else {
        setSuccessMessage("2FA verification confirmed. Entering terminal...");
      }
    } finally {
      setIsSubmitting(false);
    }
  };

  return (
    <div className="relative min-h-screen w-full flex items-center justify-center bg-[#060913] text-slate-100 overflow-hidden font-sans p-4 sm:p-6">
      {/* Ambient Aura & Grid */}
      <div className="absolute inset-0 pointer-events-none">
        <div className="absolute top-1/4 left-1/2 -translate-x-1/2 -translate-y-1/2 w-[700px] h-[500px] bg-cyan-500/10 rounded-full blur-[140px]" />
        <div className="absolute bottom-1/4 left-1/3 w-[500px] h-[400px] bg-emerald-500/10 rounded-full blur-[120px]" />
        <div className="absolute inset-0 bg-[radial-gradient(#1e293b_1px,transparent_1px)] [background-size:24px_24px] opacity-25" />
      </div>

      {/* Main Login Card */}
      <div className="relative z-10 w-full max-w-lg bg-[#0B132B]/85 backdrop-blur-xl border border-slate-800 rounded-3xl p-6 sm:p-8 shadow-[0_25px_60px_-15px_rgba(0,0,0,0.8)]">
        {/* Terminal Header */}
        <div className="flex flex-col items-center text-center mb-6">
          <div className="relative mb-3">
            <div className="h-16 w-16 rounded-2xl bg-gradient-to-tr from-cyan-500 to-emerald-400 p-[1.5px] shadow-lg shadow-cyan-500/20">
              <div className="h-full w-full bg-[#060913] rounded-2xl flex items-center justify-center">
                <ShieldCheck className="h-8 w-8 text-cyan-400" />
              </div>
            </div>
            <div className="absolute -bottom-1 -right-1 h-5 w-5 rounded-full bg-emerald-500 border-2 border-[#060913] flex items-center justify-center">
              <Sparkles className="h-3 w-3 text-white" />
            </div>
          </div>

          <div className="flex items-center gap-2 mb-1">
            <span className="text-[11px] font-mono tracking-widest uppercase px-2.5 py-0.5 rounded-full bg-cyan-500/10 border border-cyan-500/30 text-cyan-300 font-semibold">
              ALPHA ALGO TERMINAL
            </span>
            <span className="text-[11px] font-mono tracking-widest uppercase px-2.5 py-0.5 rounded-full bg-emerald-500/10 border border-emerald-500/30 text-emerald-300 font-semibold flex items-center gap-1">
              <span className="h-1.5 w-1.5 rounded-full bg-emerald-400 animate-pulse" />
              SECURE ACCESS
            </span>
          </div>

          <h1 className="text-2xl sm:text-3xl font-black font-mono tracking-wide text-white mt-1">
            ALPHA ALGO TERMINAL
          </h1>
          <p className="text-xs sm:text-sm text-slate-400 font-mono mt-1">
            Institutional Algorithmic Trading Platform Access Gate
          </p>
        </div>

        {/* Security Telemetry Pill */}
        <div className="grid grid-cols-3 gap-2 mb-6 text-center text-[10px] font-mono text-slate-400 bg-slate-900/60 border border-slate-800/80 rounded-xl p-2">
          <div className="flex items-center justify-center gap-1.5 text-slate-300">
            <Lock className="h-3 w-3 text-cyan-400" />
            <span>HttpOnly Cookie</span>
          </div>
          <div className="flex items-center justify-center gap-1.5 text-slate-300 border-x border-slate-800">
            <Mail className="h-3 w-3 text-emerald-400" />
            <span>Email OTP (Resend)</span>
          </div>
          <div className="flex items-center justify-center gap-1.5 text-slate-300">
            <Shield className="h-3 w-3 text-indigo-400" />
            <span>Anti-Brute Force</span>
          </div>
        </div>

        {/* Lockout Warning Banner */}
        {lockoutSec > 0 && (
          <div className="mb-5 p-3.5 bg-rose-500/15 border border-rose-500/40 rounded-2xl flex items-center gap-3 text-rose-300 text-xs font-mono animate-pulse">
            <AlertTriangle className="h-5 w-5 text-rose-400 shrink-0" />
            <div>
              <p className="font-bold">Anti-Brute Force Protection Active</p>
              <p className="text-[11px] text-rose-400">
                Rate limit enforced. Retry available in{" "}
                <span className="font-bold underline">{lockoutSec}s</span>.
              </p>
            </div>
          </div>
        )}

        {/* Error Message */}
        {errorMessage && (
          <div className="mb-5 p-3 bg-rose-500/10 border border-rose-500/30 rounded-xl text-xs font-mono text-rose-300 flex items-center gap-2">
            <AlertTriangle className="h-4 w-4 text-rose-400 shrink-0" />
            <span>{errorMessage}</span>
          </div>
        )}

        {/* Success Message */}
        {successMessage && (
          <div className="mb-5 p-3 bg-emerald-500/10 border border-emerald-500/30 rounded-xl text-xs font-mono text-emerald-300 flex items-center gap-2">
            <CheckCircle2 className="h-4 w-4 text-emerald-400 shrink-0" />
            <span>{successMessage}</span>
          </div>
        )}

        {/* =================================================================== */}
        {/* STAGE 1: DUAL-MODE AUTHENTICATION SELECTOR & FORMS                  */}
        {/* =================================================================== */}
        {authStep === "credentials" && (
          <div className="space-y-4">
            {/* Mode Switcher Tabs */}
            <div className="flex rounded-2xl bg-slate-900/90 p-1 border border-slate-800 shadow-inner">
              <button
                type="button"
                onClick={() => {
                  setLoginMode("instant_otp");
                  setErrorMessage(null);
                }}
                className={`flex-1 flex items-center justify-center gap-2 py-2.5 px-3 rounded-xl text-xs font-mono font-bold transition-all ${
                  loginMode === "instant_otp"
                    ? "bg-gradient-to-r from-cyan-500/20 to-emerald-500/20 text-cyan-300 border border-cyan-500/40 shadow-sm shadow-cyan-500/10"
                    : "text-slate-400 hover:text-slate-200"
                }`}
              >
                <Mail className="h-4 w-4 text-cyan-400" />
                <span>Instant Email OTP</span>
              </button>
              <button
                type="button"
                onClick={() => {
                  setLoginMode("password");
                  setErrorMessage(null);
                }}
                className={`flex-1 flex items-center justify-center gap-2 py-2.5 px-3 rounded-xl text-xs font-mono font-bold transition-all ${
                  loginMode === "password"
                    ? "bg-gradient-to-r from-cyan-500/20 to-emerald-500/20 text-cyan-300 border border-cyan-500/40 shadow-sm shadow-cyan-500/10"
                    : "text-slate-400 hover:text-slate-200"
                }`}
              >
                <KeyRound className="h-4 w-4 text-emerald-400" />
                <span>Password + OTP</span>
              </button>
            </div>

            {/* TAB 1: INSTANT EMAIL OTP (PASSWORDLESS) */}
            {loginMode === "instant_otp" && (
              <form onSubmit={handleSendInstantOTP} className="space-y-4">
                <div>
                  <label className="block text-xs font-mono text-slate-300 uppercase tracking-wider mb-1.5">
                    Authorized Email Address / Username
                  </label>
                  <div className="relative">
                    <div className="absolute inset-y-0 left-0 pl-3.5 flex items-center pointer-events-none text-slate-500">
                      <Mail className="h-4 w-4 text-cyan-400" />
                    </div>
                    <input
                      id="instant-otp-email"
                      name="email"
                      type="text"
                      autoComplete="email"
                      value={emailInput}
                      onChange={(e) => setEmailInput(e.target.value)}
                      placeholder="ashishparadkar1999@gmail.com"
                      disabled={isSubmitting || lockoutSec > 0}
                      className="w-full bg-[#060913]/90 border border-slate-700/80 rounded-xl pl-10 pr-4 py-2.5 text-sm font-mono text-white placeholder-slate-600 focus:outline-none focus:border-cyan-400 focus:ring-1 focus:ring-cyan-400 transition-all disabled:opacity-50"
                    />
                  </div>
                  <p className="text-[11px] font-mono text-slate-400 mt-1.5">
                    A secure 6-digit verification code will be dispatched to this inbox.
                  </p>
                </div>

                {/* Operator Email Preset Button */}
                <div className="pt-1">
                  <button
                    type="button"
                    onClick={() => setEmailInput("ashishparadkar1999@gmail.com")}
                    className="w-full flex items-center justify-between px-3 py-2 rounded-xl bg-cyan-950/30 border border-cyan-500/30 text-cyan-300 hover:bg-cyan-500/15 hover:border-cyan-400 transition-all text-left text-xs font-mono group"
                  >
                    <div className="flex items-center gap-2">
                      <Zap className="h-3.5 w-3.5 text-cyan-400 group-hover:scale-110 transition-transform" />
                      <span>Operator: ashishparadkar1999@gmail.com</span>
                    </div>
                    <span className="text-[10px] px-2 py-0.5 rounded bg-cyan-500/20 text-cyan-200 border border-cyan-500/30 font-semibold">
                      Use Default
                    </span>
                  </button>
                </div>

                <div className="pt-2">
                  <button
                    type="submit"
                    disabled={isSubmitting || lockoutSec > 0 || !emailInput.trim()}
                    className="w-full flex items-center justify-center gap-2 py-3 px-4 rounded-xl bg-gradient-to-r from-cyan-500 to-emerald-500 hover:from-cyan-400 hover:to-emerald-400 text-slate-950 font-bold font-mono text-sm tracking-wide shadow-lg shadow-cyan-500/20 transition-all disabled:opacity-50 disabled:cursor-not-allowed"
                  >
                    {isSubmitting ? (
                      <>
                        <RefreshCw className="h-4 w-4 animate-spin" />
                        <span>Dispatching Verification Code...</span>
                      </>
                    ) : (
                      <>
                        <Mail className="h-4 w-4" />
                        <span>Send 6-Digit OTP to Email</span>
                        <ArrowRight className="h-4 w-4" />
                      </>
                    )}
                  </button>
                </div>

                {/* Direct Bypass: Enter OTP Code if already received */}
                <div className="pt-2 text-center">
                  <button
                    type="button"
                    onClick={() => {
                      setAuthStep("email_otp");
                      const target = emailInput.trim() || "ashishparadkar1999@gmail.com";
                      setDestinationEmail(target);
                      try {
                        sessionStorage.setItem("quantos_otp_destination_email", target);
                      } catch {}
                    }}
                    className="text-xs font-mono text-cyan-400/90 hover:text-cyan-300 transition-colors inline-flex items-center gap-1.5 hover:underline underline-offset-4"
                  >
                    <span>Already received an email code? Enter 6-digit OTP</span>
                    <ArrowRight className="h-3 w-3" />
                  </button>
                </div>
              </form>
            )}

            {/* TAB 2: TRADITIONAL PASSWORD + EMAIL OTP (2-STEP GATE) */}
            {loginMode === "password" && (
              <form onSubmit={handleSubmitCredentials} className="space-y-4">
                {/* Username / Email Input */}
                <div>
                  <label className="block text-xs font-mono text-slate-300 uppercase tracking-wider mb-1.5">
                    Operator Identity (Username or Email)
                  </label>
                  <div className="relative">
                    <div className="absolute inset-y-0 left-0 pl-3.5 flex items-center pointer-events-none text-slate-500">
                      <User className="h-4 w-4" />
                    </div>
                    <input
                      id="login-username"
                      name="username"
                      type="text"
                      autoComplete="username"
                      value={username}
                      onChange={(e) => setUsername(e.target.value)}
                      placeholder="admin or ashishparadkar1999@gmail.com"
                      disabled={isSubmitting || lockoutSec > 0}
                      className="w-full bg-[#060913]/90 border border-slate-700/80 rounded-xl pl-10 pr-4 py-2.5 text-sm font-mono text-white placeholder-slate-600 focus:outline-none focus:border-cyan-400 focus:ring-1 focus:ring-cyan-400 transition-all disabled:opacity-50"
                    />
                  </div>
                </div>

                {/* Password Input */}
                <div>
                  <div className="flex items-center justify-between mb-1.5">
                    <label className="text-xs font-mono text-slate-300 uppercase tracking-wider">
                      Master Password
                    </label>
                    {isCapsOn && (
                      <span className="text-[11px] font-mono text-amber-400 flex items-center gap-1">
                        <AlertTriangle className="h-3 w-3" /> Caps Lock Active
                      </span>
                    )}
                  </div>
                  <div className="relative">
                    <div className="absolute inset-y-0 left-0 pl-3.5 flex items-center pointer-events-none text-slate-500">
                      <KeyRound className="h-4 w-4" />
                    </div>
                    <input
                      id="login-password"
                      name="password"
                      type={showPassword ? "text" : "password"}
                      autoComplete="current-password"
                      value={password}
                      onChange={(e) => setPassword(e.target.value)}
                      onKeyUp={handleKeyUp}
                      placeholder="••••••••••••"
                      disabled={isSubmitting || lockoutSec > 0}
                      className="w-full bg-[#060913]/90 border border-slate-700/80 rounded-xl pl-10 pr-10 py-2.5 text-sm font-mono text-white placeholder-slate-600 focus:outline-none focus:border-cyan-400 focus:ring-1 focus:ring-cyan-400 transition-all disabled:opacity-50"
                    />
                    <button
                      type="button"
                      onClick={() => setShowPassword(!showPassword)}
                      className="absolute inset-y-0 right-0 pr-3.5 flex items-center text-slate-400 hover:text-slate-200 transition-colors"
                    >
                      {showPassword ? <EyeOff className="h-4 w-4" /> : <Eye className="h-4 w-4" />}
                    </button>
                  </div>

                  {/* Password Strength Meter */}
                  {password.length > 0 && (
                    <div className="mt-2.5 p-2.5 bg-slate-900/60 border border-slate-800 rounded-xl space-y-2">
                      <div className="flex items-center justify-between text-[11px] font-mono">
                        <span className="text-slate-400">Security Strength:</span>
                        <span className="font-bold text-slate-200">{strength.label}</span>
                      </div>
                      <div className="w-full h-1.5 bg-slate-800 rounded-full overflow-hidden">
                        <div
                          className={`h-full ${strength.color} transition-all duration-300`}
                          style={{ width: `${strength.score}%` }}
                        />
                      </div>
                      <div className="grid grid-cols-2 gap-1 pt-1 text-[10px] font-mono text-slate-400">
                        <span className={`flex items-center gap-1 ${strength.criteria.minLength ? "text-emerald-400" : ""}`}>
                          <Check className="h-3 w-3" /> 10+ Characters
                        </span>
                        <span className={`flex items-center gap-1 ${strength.criteria.hasUpper && strength.criteria.hasLower ? "text-emerald-400" : ""}`}>
                          <Check className="h-3 w-3" /> Upper & Lowercase
                        </span>
                        <span className={`flex items-center gap-1 ${strength.criteria.hasNumber ? "text-emerald-400" : ""}`}>
                          <Check className="h-3 w-3" /> Numbers (0-9)
                        </span>
                        <span className={`flex items-center gap-1 ${strength.criteria.hasSpecial ? "text-emerald-400" : ""}`}>
                          <Check className="h-3 w-3" /> Special Symbol (!@#$)
                        </span>
                      </div>
                    </div>
                  )}
                </div>

                {/* Remember Me & Attempt Counter & Forgot Password */}
                <div className="flex items-center justify-between text-xs font-mono text-slate-400 pt-1">
                  <label className="flex items-center gap-2 cursor-pointer select-none">
                    <input
                      type="checkbox"
                      checked={rememberMe}
                      onChange={(e) => setRememberMe(e.target.checked)}
                      className="rounded border-slate-700 bg-slate-900 text-cyan-500 focus:ring-cyan-400"
                    />
                    <span>Trust this terminal</span>
                  </label>
                  <a
                    href="/forgot-password"
                    className="text-cyan-400 hover:text-cyan-300 transition-colors font-medium hover:underline"
                  >
                    Forgot Password?
                  </a>
                </div>

                {failedAttempts > 0 && lockoutSec === 0 && (
                  <div className="text-right text-[11px] font-mono text-amber-400">
                    Failed Attempts: {failedAttempts}/5
                  </div>
                )}

                {/* Operator Quick-Fill ONLY in dev when DEMO mode enabled */}
                {isQuickFillAvailable && (
                  <div className="pt-2">
                    <button
                      type="button"
                      onClick={handleQuickFill}
                      className="w-full flex items-center justify-between px-3 py-2 rounded-xl bg-cyan-950/30 border border-cyan-500/30 text-cyan-300 hover:bg-cyan-500/15 hover:border-cyan-400 transition-all text-left text-xs font-mono group"
                    >
                      <div className="flex items-center gap-2">
                        <Zap className="h-3.5 w-3.5 text-cyan-400 group-hover:scale-110 transition-transform" />
                        <span>Development Bootstrap Credentials</span>
                      </div>
                      <span className="text-[10px] px-2 py-0.5 rounded bg-cyan-500/20 text-cyan-200 border border-cyan-500/30 font-semibold">
                        Dev Fill
                      </span>
                    </button>
                  </div>
                )}

                {/* Action Buttons */}
                <div className="pt-2 space-y-2.5">
                  <button
                    type="submit"
                    disabled={isSubmitting || lockoutSec > 0}
                    className="w-full flex items-center justify-center gap-2 py-3 px-4 rounded-xl bg-gradient-to-r from-cyan-500 to-emerald-500 hover:from-cyan-400 hover:to-emerald-400 text-slate-950 font-bold font-mono text-sm tracking-wide shadow-lg shadow-cyan-500/20 transition-all disabled:opacity-50 disabled:cursor-not-allowed"
                  >
                    {isSubmitting ? (
                      <>
                        <RefreshCw className="h-4 w-4 animate-spin" />
                        <span>Verifying Credentials...</span>
                      </>
                    ) : (
                      <>
                        <Lock className="h-4 w-4" />
                        <span>Continue to Two-Step Verification</span>
                        <ArrowRight className="h-4 w-4" />
                      </>
                    )}
                  </button>
                </div>
              </form>
            )}
          </div>
        )}

        {/* =================================================================== */}
        {/* STAGE 2A: EMAIL OTP VERIFICATION (DEFAULT 2-STEP AUTH)              */}
        {/* =================================================================== */}
        {authStep === "email_otp" && (
          <div className="space-y-5">
            <div className="text-center">
              <div className="inline-flex p-3 rounded-2xl bg-cyan-500/10 border border-cyan-500/30 text-cyan-400 mb-2">
                <Mail className="h-6 w-6" />
              </div>
              <h2 className="text-lg font-bold font-mono text-white">
                Two-Step Email Verification
              </h2>
              <p className="text-xs text-slate-400 font-mono mt-1">
                Enter the 6-digit code sent to{" "}
                <span className="text-cyan-300 font-semibold">{destinationEmail || "your email"}</span>.
              </p>
            </div>

            {/* Dev OTP Auto-Fill Helper */}
            {devOtp && (
              <div className="flex items-center justify-center -mt-1 mb-2">
                <button
                  type="button"
                  onClick={() => {
                    const digits = devOtp.split("");
                    setOtpDigits(digits);
                    submitEmailOTP(devOtp);
                  }}
                  className={`flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-cyan-950/60 border border-cyan-500/40 text-cyan-300 hover:bg-cyan-900/50 text-xs font-mono transition-all ${devOtpFlash ? "ring-2 ring-cyan-400 scale-105" : ""}`}
                >
                  <Zap className="h-3.5 w-3.5 text-cyan-400" />
                  <span>Dev OTP Auto-Fill ({devOtp})</span>
                </button>
              </div>
            )}

            {/* Verification Code Input Boxes (Adaptive 6 or 8 Digits) */}
            <div>
              <div className={`flex justify-center my-4 ${otpDigits.length > 6 ? "gap-1.5 sm:gap-2" : "gap-2 sm:gap-3"}`}>
                {otpDigits.map((digit, idx) => (
                  <input
                    key={idx}
                    ref={(el) => {
                      digitInputRefs.current[idx] = el;
                    }}
                    type="text"
                    inputMode="numeric"
                    autoComplete={idx === 0 ? "one-time-code" : "off"}
                    maxLength={1}
                    value={digit}
                    onChange={(e) => handleDigitChange(idx, e.target.value)}
                    onKeyDown={(e) => handleDigitKeyDown(idx, e)}
                    onPaste={handleDigitPaste}
                    disabled={isSubmitting}
                    className={`text-center font-mono font-bold bg-[#060913] border border-slate-700 rounded-xl text-cyan-300 focus:outline-none focus:border-cyan-400 focus:ring-1 focus:ring-cyan-400 transition-all ${
                      otpDigits.length > 6
                        ? "w-8 h-11 sm:w-10 sm:h-13 text-lg sm:text-xl"
                        : "w-11 h-13 sm:w-12 sm:h-14 text-xl"
                    }`}
                  />
                ))}
              </div>

              {/* Length Mode Switcher */}
              <div className="flex justify-center -mt-1 mb-3">
                <button
                  type="button"
                  onClick={() => {
                    const nextLen = otpDigits.length === 8 ? 6 : 8;
                    const newDigits = Array(nextLen).fill("");
                    for (let i = 0; i < Math.min(nextLen, otpDigits.length); i++) {
                      newDigits[i] = otpDigits[i];
                    }
                    setOtpDigits(newDigits);
                    setTimeout(() => {
                      const firstEmpty = newDigits.findIndex((d) => !d);
                      digitInputRefs.current[firstEmpty !== -1 ? firstEmpty : nextLen - 1]?.focus();
                    }, 50);
                  }}
                  className="text-[11px] font-mono text-cyan-400/80 hover:text-cyan-300 underline cursor-pointer"
                >
                  {otpDigits.length === 8 ? "Switch to 6-digit code entry" : "Switch to 8-digit code entry"}
                </button>
              </div>
            </div>

            {/* Action Buttons */}
            <div className="space-y-2.5">
              <button
                type="button"
                onClick={() => submitEmailOTP()}
                disabled={isSubmitting || otpDigits.some((d) => d === "")}
                className="w-full flex items-center justify-center gap-2 py-3 px-4 rounded-xl bg-gradient-to-r from-cyan-500 to-emerald-500 hover:from-cyan-400 hover:to-emerald-400 text-slate-950 font-bold font-mono text-sm tracking-wide shadow-lg shadow-cyan-500/20 transition-all disabled:opacity-50"
              >
                {isSubmitting ? (
                  <>
                    <RefreshCw className="h-4 w-4 animate-spin" />
                    <span>Verifying Code...</span>
                  </>
                ) : (
                  <>
                    <CheckCircle2 className="h-4 w-4" />
                    <span>Verify Code & Enter Terminal</span>
                  </>
                )}
              </button>

              <div className="flex items-center justify-between text-xs font-mono pt-2">
                <button
                  type="button"
                  onClick={handleResendOTP}
                  disabled={resendCooldown > 0 || isResending}
                  className="flex items-center gap-1.5 text-cyan-400 hover:text-cyan-300 disabled:text-slate-600 transition-colors"
                >
                  <RotateCw className={`h-3.5 w-3.5 ${isResending ? "animate-spin" : ""}`} />
                  <span>
                    {resendCooldown > 0
                      ? `Resend Code in ${resendCooldown}s`
                      : "Resend Code"}
                  </span>
                </button>
                <button
                  type="button"
                  onClick={() => {
                    setAuthStep("credentials");
                    setChallengeId(null);
                    setDestinationEmail("");
                    try {
                      sessionStorage.removeItem("quantos_otp_challenge_id");
                      sessionStorage.removeItem("quantos_otp_destination_email");
                    } catch {}
                    setErrorMessage(null);
                    setSuccessMessage(null);
                  }}
                  className="text-slate-400 hover:text-slate-200 transition-colors"
                >
                  Back to Login
                </button>
              </div>
            </div>
          </div>
        )}

        {/* =================================================================== */}
        {/* STAGE 2B: TOTP AUTHENTICATOR APP VERIFICATION                       */}
        {/* =================================================================== */}
        {authStep === "totp" && (
          <div className="space-y-5">
            <div className="text-center">
              <div className="inline-flex p-3 rounded-2xl bg-cyan-500/10 border border-cyan-500/30 text-cyan-400 mb-2">
                <ShieldCheck className="h-6 w-6" />
              </div>
              <h2 className="text-lg font-bold font-mono text-white">
                Two-Factor Security Verification
              </h2>
              <p className="text-xs text-slate-400 font-mono mt-1">
                {useRecoveryCode
                  ? "Enter one of your single-use recovery codes (e.g. ABCD-EF12-3456)."
                  : "Enter the 6-digit verification code generated by your Authenticator App."}
              </p>
            </div>

            {!useRecoveryCode ? (
              <div>
                <div className="flex justify-center gap-2 sm:gap-3 my-4">
                  {otpDigits.map((digit, idx) => (
                    <input
                      key={idx}
                      ref={(el) => {
                        digitInputRefs.current[idx] = el;
                      }}
                      type="text"
                      inputMode="numeric"
                      maxLength={1}
                      value={digit}
                      onChange={(e) => handleDigitChange(idx, e.target.value)}
                      onKeyDown={(e) => handleDigitKeyDown(idx, e)}
                      onPaste={handleDigitPaste}
                      disabled={isSubmitting}
                      className="w-11 h-13 sm:w-12 sm:h-14 text-center text-xl font-mono font-bold bg-[#060913] border border-slate-700 rounded-xl text-cyan-300 focus:outline-none focus:border-cyan-400 focus:ring-1 focus:ring-cyan-400 transition-all"
                    />
                  ))}
                </div>
              </div>
            ) : (
              <div>
                <label className="block text-xs font-mono text-slate-300 uppercase tracking-wider mb-1.5">
                  Single-Use Recovery Code
                </label>
                <input
                  type="text"
                  value={recoveryCode}
                  onChange={(e) => setRecoveryCode(e.target.value)}
                  placeholder="XXXX-XXXX-XXXX"
                  disabled={isSubmitting}
                  className="w-full bg-[#060913]/90 border border-slate-700/80 rounded-xl px-4 py-2.5 text-sm font-mono text-white placeholder-slate-600 focus:outline-none focus:border-cyan-400 focus:ring-1 focus:ring-cyan-400 transition-all uppercase"
                />
                <p className="text-[11px] font-mono text-slate-500 mt-1">
                  Each recovery code can only be used once. It will be permanently consumed upon authentication.
                </p>
              </div>
            )}

            {/* 2FA Action Buttons */}
            <div className="space-y-2.5">
              <button
                type="button"
                onClick={() => submitTOTP()}
                disabled={isSubmitting}
                className="w-full flex items-center justify-center gap-2 py-3 px-4 rounded-xl bg-gradient-to-r from-cyan-500 to-emerald-500 hover:from-cyan-400 hover:to-emerald-400 text-slate-950 font-bold font-mono text-sm tracking-wide shadow-lg shadow-cyan-500/20 transition-all disabled:opacity-50"
              >
                {isSubmitting ? (
                  <>
                    <RefreshCw className="h-4 w-4 animate-spin" />
                    <span>Verifying Code...</span>
                  </>
                ) : (
                  <>
                    <CheckCircle2 className="h-4 w-4" />
                    <span>Verify & Grant Access</span>
                  </>
                )}
              </button>

              <div className="flex items-center justify-between text-xs font-mono pt-1">
                <button
                  type="button"
                  onClick={() => setUseRecoveryCode(!useRecoveryCode)}
                  className="text-slate-400 hover:text-cyan-300 transition-colors"
                >
                  {useRecoveryCode ? "← Use 6-Digit Authenticator Code" : "Use Single-Use Recovery Code →"}
                </button>
                <button
                  type="button"
                  onClick={() => {
                    setAuthStep("credentials");
                    setChallengeId(null);
                    setDestinationEmail("");
                    try {
                      sessionStorage.removeItem("quantos_otp_challenge_id");
                      sessionStorage.removeItem("quantos_otp_destination_email");
                    } catch {}
                    setErrorMessage(null);
                  }}
                  className="text-slate-400 hover:text-slate-200 transition-colors"
                >
                  Back to Login
                </button>
              </div>
            </div>
          </div>
        )}

        {/* Security Audit Footer */}
        <div className="mt-6 pt-4 border-t border-slate-800/80 text-center text-[10px] font-mono text-slate-500">
          <p>
            Cryptographically sealed session. All authentication events logged to immutable security audit ledger.
          </p>
        </div>
      </div>
    </div>
  );
}
