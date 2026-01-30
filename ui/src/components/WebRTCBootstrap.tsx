'use client';

import { useEffect } from 'react';

export default function WebRTCBootstrap() {
  useEffect(() => {
    if (typeof window === 'undefined') return;

    // Prevent double patching (Next.js Fast Refresh safe)
    if ((window as any).__webrtc_patched) return;
    (window as any).__webrtc_patched = true;

    const OriginalPC = window.RTCPeerConnection;

    (window as any).__pcs = [];

    window.RTCPeerConnection = function (...args) {
      const pc = new OriginalPC(...args);
      (window as any).__pcs.push(pc);
      console.log('🎯 RTCPeerConnection captured', pc);
      return pc;
    };

    console.log('✅ WebRTC patched early');
  }, []);

  return null;
}
