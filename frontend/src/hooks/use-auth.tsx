"use client";

import { createContext, useContext, useEffect, useState, type ReactNode } from "react";
import { useRouter, usePathname } from "next/navigation";
import { formatApiError } from "@/lib/api-errors";
import {
  clearAccessToken,
  hasSessionMarker,
  postLoginPath,
  refreshAccessToken,
  revokeServerSession,
  setAccessToken,
} from "@/lib/auth-session";

interface User {
  id: number;
  email: string;
  username: string;
}

interface AuthContextType {
  user: User | null;
  token: string | null;
  isLoading: boolean;
  login: (email: string, password: string) => Promise<void>;
  register: (email: string, username: string, password: string) => Promise<void>;
  logout: () => void;
}

const AuthContext = createContext<AuthContextType | undefined>(undefined);

const API_BASE = process.env.NEXT_PUBLIC_API_URL ?? "http://localhost:8000";

export function AuthProvider({ children }: { children: ReactNode }) {
  const [user, setUser] = useState<User | null>(null);
  const [token, setToken] = useState<string | null>(null);
  const [isLoading, setIsLoading] = useState(true);
  const router = useRouter();
  const pathname = usePathname();

  // Check for existing token on mount
  useEffect(() => {
    const storedToken = localStorage.getItem("access_token");
    if (storedToken) {
      setToken(storedToken);
      // Validate token by fetching user info
      void fetchUser(storedToken);
    } else if (hasSessionMarker()) {
      // Signed in before but the access token is gone (cleared storage, new browser
      // profile sharing cookies): the refresh cookie can still bring the session back.
      void restoreSession();
    } else {
      setIsLoading(false);
    }
    // Runs once, on mount: the helpers below only close over stable setters.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // Redirect logic
  useEffect(() => {
    if (isLoading) return;

    const isAuthPage = pathname === "/login" || pathname === "/register";
    const isPublicPage = pathname.startsWith("/embed"); // Embed pages are public, no auth required

    if (!token && !isAuthPage && !isPublicPage) {
      const here = `${window.location.pathname}${window.location.search}`;
      router.push(`/login?next=${encodeURIComponent(here)}`);
    } else if (token && isAuthPage) {
      router.push(postLoginPath());
    }
  }, [token, isLoading, pathname, router]);

  const restoreSession = async () => {
    if ((await refreshAccessToken()) === "ok") {
      const restored = localStorage.getItem("access_token");
      if (restored) {
        setToken(restored);
        await fetchUser(restored);
        return;
      }
    }
    setIsLoading(false);
  };

  const fetchUser = async (accessToken: string, retried = false): Promise<void> => {
    try {
      const response = await fetch(`${API_BASE}/api/v1/auth/me`, {
        headers: {
          Authorization: `Bearer ${accessToken}`,
        },
      });

      if (response.ok) {
        const userData = await response.json();
        setUser(userData);
      } else if (response.status === 401) {
        // The access token expired: one refresh, then ask again. Only a refused
        // refresh signs the user out.
        if (!retried) {
          const refreshed = await refreshAccessToken();
          const next = localStorage.getItem("access_token");
          if (refreshed === "ok" && next) {
            setToken(next);
            return await fetchUser(next, true);
          }
          if (refreshed === "unavailable") return;
        }
        clearAccessToken();
        setToken(null);
      }
      // Any other failure (5xx, network) says nothing about the token. Keep it, so a
      // blip does not log the user out; the next request will find out.
    } catch {
      // Network error: keep the token for the same reason.
    } finally {
      setIsLoading(false);
    }
  };

  const login = async (email: string, password: string) => {
    const formData = new URLSearchParams();
    formData.append("username", email);
    formData.append("password", password);

    const response = await fetch(`${API_BASE}/api/v1/auth/login`, {
      method: "POST",
      credentials: "include", // lets the API set the refresh cookie
      headers: {
        "Content-Type": "application/x-www-form-urlencoded",
      },
      body: formData,
    });

    if (!response.ok) {
      const error = await response.json().catch(() => ({ detail: "Login failed" }));
      throw new Error(formatApiError(error.detail, "Login failed"));
    }

    const data = await response.json();
    setAccessToken(data.access_token);
    setToken(data.access_token);
    await fetchUser(data.access_token);
    router.push(postLoginPath());
  };

  const register = async (email: string, username: string, password: string) => {
    const response = await fetch(`${API_BASE}/api/v1/auth/register`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
      },
      body: JSON.stringify({ email, username, password }),
    });

    if (!response.ok) {
      const error = await response.json().catch(() => ({ detail: "Registration failed" }));
      throw new Error(formatApiError(error.detail, "Registration failed"));
    }

    // Auto-login after registration
    await login(email, password);
  };

  const logout = () => {
    clearAccessToken();
    revokeServerSession();
    setToken(null);
    setUser(null);
    router.push("/login");
  };

  return (
    <AuthContext.Provider value={{ user, token, isLoading, login, register, logout }}>
      {children}
    </AuthContext.Provider>
  );
}

export function useAuth() {
  const context = useContext(AuthContext);
  if (context === undefined) {
    throw new Error("useAuth must be used within an AuthProvider");
  }
  return context;
}
