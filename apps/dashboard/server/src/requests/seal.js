// Sealing the pickup-link payload (account requests, contract C1). Only the friend's pickup link can open it:
// the browser that sent the request holds the private key in the link's "#" part, which never reaches a server.
//
//   ephemeral P-256 key pair -> ECDH(ephemeral private, friend's public), 256 bits
//   -> HKDF-SHA-256 (salt: 32 zero bytes, info: UTF-8 "homebknet-ticket-v1") -> AES-256-GCM key
//   12-byte random IV; additional data: the UTF-8 request id
//   sealed = {v: 1, epk: b64url(raw 65-byte ephemeral public key), iv: b64url, ct: b64url(ciphertext + tag)}
//
// Node's WebCrypto (crypto.webcrypto), so the page reverses it with the same browser API.
import { webcrypto } from 'node:crypto';

const { subtle } = webcrypto;
export const TICKET_INFO = 'homebknet-ticket-v1';
export const SEALED_VERSION = 1;
const CURVE = { name: 'ECDH', namedCurve: 'P-256' };
const utf8 = (s) => new TextEncoder().encode(String(s));
export const b64url = (bytes) => Buffer.from(bytes instanceof ArrayBuffer ? new Uint8Array(bytes) : bytes).toString('base64url');

export class SealError extends Error {
  constructor(message) {
    super(message);
    this.name = 'SealError';
  }
}

// The friend's public key as the Worker stores it: base64url (no padding) of the raw uncompressed point.
export function decodePublicKey(value) {
  if (typeof value !== 'string' || !/^[A-Za-z0-9_-]{86,88}$/.test(value)) throw new SealError('public key is not base64url');
  const raw = Buffer.from(value, 'base64url');
  if (raw.length !== 65 || raw[0] !== 0x04) throw new SealError('public key is not a raw uncompressed P-256 point');
  return new Uint8Array(raw);
}

async function aesKey(sharedBits) {
  const hkdf = await subtle.importKey('raw', sharedBits, 'HKDF', false, ['deriveKey']);
  return subtle.deriveKey(
    { name: 'HKDF', hash: 'SHA-256', salt: new Uint8Array(32), info: utf8(TICKET_INFO) },
    hkdf,
    { name: 'AES-GCM', length: 256 },
    false,
    ['encrypt', 'decrypt'],
  );
}

// payload: {username, password, server}; id: the request id (bound as additional data).
export async function seal({ publicKey, id, payload }) {
  let friend;
  try {
    friend = await subtle.importKey('raw', decodePublicKey(publicKey), CURVE, false, []);
  } catch (err) {
    if (err instanceof SealError) throw err;
    throw new SealError('public key is not a valid P-256 point');
  }
  const eph = await subtle.generateKey(CURVE, true, ['deriveBits']);
  const bits = await subtle.deriveBits({ name: 'ECDH', public: friend }, eph.privateKey, 256);
  const key = await aesKey(bits);
  const iv = webcrypto.getRandomValues(new Uint8Array(12));
  const plaintext = utf8(JSON.stringify({ username: payload.username, password: payload.password, server: payload.server }));
  const ct = await subtle.encrypt({ name: 'AES-GCM', iv, additionalData: utf8(id), tagLength: 128 }, key, plaintext);
  const epk = await subtle.exportKey('raw', eph.publicKey);
  return { v: SEALED_VERSION, epk: b64url(epk), iv: b64url(iv), ct: b64url(ct) };
}
