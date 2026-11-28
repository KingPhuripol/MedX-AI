"use client";

import { ConnectionState, Room, RoomEvent, Track } from "livekit-client";
import { Headphones, Mic, MicOff, PhoneOff } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { useEncounter } from "@/components/case-context";
import { useLocale } from "@/components/providers";
import { api, errorMessage, type Schema, type Translate } from "@/lib/api";
import styles from "./nurse.module.css";

type VoiceSession = Schema<"VoiceSession">;
type Statement = Schema<"ClinicalText">;
type VoiceLine = { speaker: "agent" | "patient"; text: string };
const sessionUrl = (id: string) => `/voice/sessions/${encodeURIComponent(id)}`;
const patientSessions = (id: string) => `/voice/sessions?patient_id=${encodeURIComponent(id)}`;
const isWorker = (identity?: string) => identity?.startsWith("medx-agent-") ?? false;

function isOpen(session: VoiceSession) {
  return session.status === "active" || session.status === "extracting";
}

function voiceLine(payload: Uint8Array): { type: string; text: string } | null {
  try {
    const value: unknown = JSON.parse(new TextDecoder().decode(payload));
    if (value && typeof value === "object" && "type" in value && "text" in value &&
        typeof value.type === "string" && typeof value.text === "string" && value.text.trim()) {
      return { type: value.type, text: value.text };
    }
  } catch { /* Ignore unrecognized LiveKit data. */ }
  return null;
}

function SavedStatement({ item, t }: { item: Statement; t: Translate }) {
  const fields = item.extracted;
  const facts = [
    { label: t("Chief complaint", "อาการสำคัญ"), value: fields?.chief_complaint },
    { label: t("Onset", "เวลาที่เริ่มมีอาการ"), value: fields?.onset },
    { label: t("Symptoms", "อาการ"), value: fields?.symptoms?.join(", ") },
    { label: t("Reported allergies", "ประวัติแพ้ยาที่ผู้ป่วยแจ้ง"), value: fields?.allergies?.join(", ") },
    { label: t("Reported medications", "ยาที่ผู้ป่วยแจ้ง"), value: fields?.medications?.map((item) => item.name).join(", ") },
    { label: t("Past history", "ประวัติสุขภาพ"), value: fields?.past_history?.join(", ") },
  ].filter((fact) => fact.value);

  return <details>
    <summary>{t("Review saved transcript", "ตรวจสอบบทสนทนาที่บันทึกแล้ว")}</summary>
    {facts.length > 0 ? <dl className={styles.measurements}>
      {facts.map(({ label, value }) => <div key={label}><dt>{label}</dt><dd lang={item.language}>{value}</dd></div>)}
    </dl> : null}
    {fields?.missing_fields?.length ? <p className="muted">{t("Missing information", "ข้อมูลที่ยังขาด")} · {fields.missing_fields.join(", ")}</p> : null}
    <p className={styles.evidence} lang={item.language}>{item.text}</p>
  </details>;
}

export function VoiceIntake({ editable, saved }: { editable: boolean; saved: Statement[] }) {
  const { patient, workflow, t, refresh } = useEncounter();
  const { voiceEnabled } = useLocale();
  const encounterId = workflow.encounter.encounter_id;
  const patientId = patient.patient_id;
  const [session, setSession] = useState<VoiceSession>();
  const [consent, setConsent] = useState(false);
  const [creating, setCreating] = useState(false);
  const [error, setError] = useState<string>();
  const [monitorError, setMonitorError] = useState(false);
  const [localMic, setLocalMic] = useState(false);
  const [speaker, setSpeaker] = useState(false);
  const [remoteAudio, setRemoteAudio] = useState(true);
  const [roomState, setRoomState] = useState(ConnectionState.Disconnected);
  const [lines, setLines] = useState<VoiceLine[]>([]);
  const [partial, setPartial] = useState("");
  const room = useRef<Room | null>(null);
  const media = useRef<HTMLDivElement | null>(null);
  const writeGeneration = useRef(0);
  const refreshRef = useRef(refresh);
  const savedRef = useRef(saved);
  useEffect(() => { refreshRef.current = refresh; }, [refresh]);
  useEffect(() => { savedRef.current = saved; }, [saved]);

  useEffect(() => {
    if (!editable || !voiceEnabled) return;
    const abort = new AbortController();
    const expected = writeGeneration.current;

    async function discover() {
      try {
        const list = await api.get<VoiceSession[]>(patientSessions(patientId), abort.signal);
        // The server blocks rollover while a session is open. Only look it up on the current encounter.
        const found = list.find(isOpen) ?? list.find((entry) => savedRef.current.some((item) => item.item_id === entry.result_item_id));
        if (!abort.signal.aborted && expected === writeGeneration.current && found) setSession(found);
      } catch { /* Manual intake is still available. */ }
    }

    void discover();
    return () => abort.abort();
  }, [editable, patientId, voiceEnabled]);

  const localFake = session?.token?.startsWith("dev-fake-token");
  const watchedId = voiceEnabled && session && isOpen(session) && !localFake ? session.session_id : undefined;
  useEffect(() => {
    if (!watchedId) return;
    const id = watchedId;
    let stopped = false;
    let timer = 0;
    const abort = new AbortController();

    async function read() {
      try {
        const next = await api.get<VoiceSession>(sessionUrl(id), abort.signal);
        if (stopped) return;
        setMonitorError(false);
        setSession(next);
        if (!isOpen(next)) {
          void Promise.resolve(refreshRef.current()).catch(() => {});
          return;
        }
      } catch {
        if (stopped) return;
        setMonitorError(true);
      }
      timer = window.setTimeout(read, room.current ? 6000 : 2500);
    }

    timer = window.setTimeout(read, 1200);
    return () => { stopped = true; abort.abort(); window.clearTimeout(timer); };
  }, [watchedId]);

  useEffect(() => () => {
    const current = room.current;
    room.current = null;
    if (current) void current.disconnect();
  }, []);

  useEffect(() => {
    if (!room.current || (voiceEnabled && session?.status === "active")) return;
    if (voiceEnabled && session?.status === "extracting") {
      void room.current.localParticipant.setMicrophoneEnabled(false).catch(() => {});
    } else {
      void room.current.disconnect();
    }
  }, [session?.status, voiceEnabled]);

  async function start() {
    if (!voiceEnabled || !editable || !consent || creating) return;
    const attempt = ++writeGeneration.current;
    setCreating(true);
    setError(undefined);
    try {
      const next = await api.post<VoiceSession>(`/encounters/${encodeURIComponent(encounterId)}/voice/sessions`, {
        mode: "cascade", language: "th",
      });
      if (attempt !== writeGeneration.current) return;
      setLines([]);
      setPartial("");
      setSession(next);
    } catch (problem) {
      const code = typeof problem === "object" && problem !== null && "code" in problem ? problem.code : undefined;
      if (code === "active_session_exists") {
        try {
          const next = (await api.get<VoiceSession[]>(patientSessions(patientId))).find(isOpen);
          if (next) {
            setSession(next);
            return;
          }
        } catch { /* Keep the original error. */ }
      }
      if (code === "livekit_not_allowlisted") {
        setError(t("Voice is unavailable for this visit. Enter the chief complaint manually.", "ไม่สามารถใช้เสียงกับการมารับบริการครั้งนี้ได้ กรุณากรอกอาการสำคัญด้วยตนเอง"));
      } else {
        setError(errorMessage(problem, t));
      }
    } finally {
      setCreating(false);
    }
  }

  async function join() {
    if (!voiceEnabled || !session?.token || localFake || session.status !== "active" || room.current) return;
    const { server_url, token, session_id } = session;
    setError(undefined);
    const next = new Room();
    room.current = next;
    const audioElements = new Map<Track, HTMLMediaElement>();
    next.on(RoomEvent.ConnectionStateChanged, (state) => {
      if (room.current === next) setRoomState(state);
    });
    next.on(RoomEvent.AudioPlaybackStatusChanged, (playing) => setRemoteAudio(playing));
    next.on(RoomEvent.TrackSubscribed, (track, _publication, participant) => {
      if (track.kind !== Track.Kind.Audio || !isWorker(participant.identity)) return;
      const element = track.attach();
      audioElements.set(track, element);
      media.current?.appendChild(element);
    });
    next.on(RoomEvent.TrackUnsubscribed, (track) => {
      const element = audioElements.get(track);
      if (element) {
        track.detach(element);
        element.remove();
        audioElements.delete(track);
      }
    });
    next.on(RoomEvent.DataReceived, (payload, participant, _kind, topic) => {
      if (room.current !== next || topic !== "medx.transcript" || !isWorker(participant?.identity)) return;
      const entry = voiceLine(payload);
      if (!entry) return;
      if (entry.type === "patient_partial") {
        setPartial(entry.text);
      } else if (entry.type === "agent" || entry.type === "patient_final") {
        if (entry.type === "patient_final") setPartial("");
        setLines((prev) => [...prev, { speaker: entry.type === "agent" ? "agent" : "patient", text: entry.text }]);
      }
    });
    next.on(RoomEvent.Disconnected, () => {
      for (const [track, element] of audioElements) { track.detach(element); element.remove(); }
      audioElements.clear();
      if (room.current !== next) return;
      room.current = null;
      setRoomState(ConnectionState.Disconnected);
      setSpeaker(false);
      setLocalMic(false);
      setPartial("");
    });
    setRoomState(ConnectionState.Connecting);
    void next.startAudio().catch(() => {});

    try {
      await next.connect(server_url, token);
      if (room.current !== next) return;
      setRemoteAudio(next.canPlaybackAudio);
      setSpeaker(next.localParticipant.identity === `speaker-${session_id}`);
    } catch {
      if (room.current === next) {
        await next.disconnect();
        room.current = null;
        setRoomState(ConnectionState.Disconnected);
        setError(t("Could not join the voice room. Try reconnecting or use manual entry.", "เข้าห้องเสียงไม่สำเร็จ ลองเชื่อมต่อใหม่หรือกรอกข้อมูลด้วยตนเอง"));
      }
    }
  }

  async function toggleMic() {
    const current = room.current;
    if (!current || !speaker) return;
    try {
      setError(undefined);
      await current.localParticipant.setMicrophoneEnabled(!current.localParticipant.isMicrophoneEnabled);
      setLocalMic(current.localParticipant.isMicrophoneEnabled);
    } catch {
      setError(t("Microphone unavailable. Check the device and browser permission.", "ไม่สามารถใช้ไมโครโฟนได้ โปรดตรวจสอบอุปกรณ์และการอนุญาตในเบราว์เซอร์"));
    }
  }

  const attached = roomState === ConnectionState.Connected;
  const connecting = roomState === ConnectionState.Connecting || roomState === ConnectionState.Reconnecting;
  const latestStatement = saved.find((item) => item.item_id === session?.result_item_id) ?? saved.at(-1);
  const label = session?.status === "active"
    ? localFake ? t("Live audio unavailable", "ไม่สามารถใช้เสียงสดได้")
      : attached ? t("Voice room connected", "เชื่อมต่อห้องเสียงแล้ว")
      : session.token ? t("Ready to connect", "พร้อมเชื่อมต่อ")
      : t("Connecting the voice agent", "กำลังเชื่อมต่อ Voice Agent")
    : session?.status === "extracting" ? t("Saving the transcript", "กำลังบันทึกบทสนทนา")
    : session?.status === "completed" ? t("Voice intake saved", "บันทึกบทสนทนาแล้ว")
    : session?.status === "expired" ? t("Voice session expired", "เซสชันบันทึกเสียงหมดอายุ")
    : session?.status === "failed" ? t("Voice session failed", "ไม่สามารถบันทึกเสียงได้")
    : latestStatement ? t("Voice intake saved", "บันทึกบทสนทนาแล้ว") : undefined;

  return (
    <section className="panel stack" aria-labelledby="voice-title">
      <div className={styles.heading}><Mic size={19} aria-hidden="true" /><h2 id="voice-title">{t("Thai voice intake", "บันทึกเสียงภาษาไทย")}</h2></div>
      <div ref={media} hidden />
      {label && (voiceEnabled || latestStatement) ? <p className="badge" role="status">{label}</p> : null}
      {editable && !voiceEnabled ? <p className="notice" role="status">{t("Live voice is unavailable on this server.", "เซิร์ฟเวอร์นี้ไม่รองรับการบันทึกเสียงสด")}</p> : null}
      {editable && voiceEnabled && (!session || !isOpen(session)) ? (
        <div className="stack">
          <label className="inline"><input type="checkbox" checked={consent} onChange={(event) => setConsent(event.target.checked)} />
            {t("Patient agrees to voice recording", "ผู้ป่วยยินยอมให้บันทึกเสียง")}
          </label>
          <div><button type="button" className="btn btn-secondary" disabled={!consent || creating} onClick={() => void start()}>
            <Mic size={16} aria-hidden="true" /> {creating ? t("Starting…", "กำลังเริ่ม…") : t("Start voice intake", "เริ่มบันทึกเสียง")}
          </button></div>
        </div>
      ) : null}
      {voiceEnabled && session?.status === "active" ? (
        <div className="stack">
          {localFake ? <p className="notice" role="status">{t("Live audio is unavailable on this server. Use manual entry.", "เซิร์ฟเวอร์นี้ไม่รองรับเสียงสด กรุณากรอกข้อมูลด้วยตนเอง")}</p>
            : !session.token ? <p className="muted" role="status">{t("Waiting for the voice agent to join…", "กำลังรอ Voice Agent เข้าร่วม…")}</p>
            : !attached ? <div><button type="button" className="btn btn-primary" disabled={connecting} onClick={() => void join()}>
              <Headphones size={16} aria-hidden="true" /> {connecting ? t("Connecting…", "กำลังเชื่อมต่อ…") : lines.length ? t("Reconnect voice session", "เชื่อมต่อเซสชันเสียงใหม่") : t("Join voice session", "เข้าร่วมเซสชันเสียง")}
            </button></div> : (
              <div className="inline">
                {speaker ? <button type="button" className="btn btn-secondary" onClick={() => void toggleMic()}>
                  {localMic ? <MicOff size={16} aria-hidden="true" /> : <Mic size={16} aria-hidden="true" />}
                  {localMic ? t("Mute microphone", "ปิดไมโครโฟน") : t("Enable microphone", "เปิดไมโครโฟน")}
                </button> : <span className="muted">{t("Listening as an observer", "กำลังฟังในฐานะผู้สังเกตการณ์")}</span>}
                {!remoteAudio ? <button type="button" className="btn btn-secondary" onClick={() => void room.current?.startAudio().catch(() => {
                  setError(t("Audio playback is blocked by the browser.", "เบราว์เซอร์ปิดกั้นการเล่นเสียง"));
                })}>{t("Enable playback", "เปิดการเล่นเสียง")}</button> : null}
                <button type="button" className="btn btn-secondary" onClick={() => void room.current?.disconnect()}>
                  <PhoneOff size={16} aria-hidden="true" /> {t("Leave voice room", "ออกจากห้องเสียง")}
                </button>
              </div>
            )}
        </div>
      ) : null}
      {session?.status === "failed" && session.error ? <p className="muted">{session.error}</p> : null}
      {monitorError ? <p className="notice" role="status">{t("Voice status disconnected. Retrying…", "ขาดการเชื่อมต่อสถานะเสียง กำลังลองใหม่…")}</p> : null}
      {error ? <p className={`notice ${styles.error}`} role="alert">{error}</p> : null}
      {voiceEnabled && session?.status === "active" && (lines.length > 0 || partial) ? (
        <ol className={styles.voiceTranscript} aria-label={t("Live transcript", "บทสนทนาสด")} lang="th">
          {lines.map(({ speaker: role, text }, index) => <li key={index}>
            <strong>{role === "agent" ? t("Voice agent", "Voice Agent") : t("Patient", "ผู้ป่วย")}</strong><p>{text}</p>
          </li>)}
          {partial ? <li className="muted"><p>{partial}</p></li> : null}
        </ol>
      ) : null}
      {latestStatement ? <SavedStatement item={latestStatement} t={t} /> : null}
      {editable ? <p><a href="#complaint-title">{t("Enter the chief complaint manually", "กรอกอาการสำคัญด้วยตนเอง")}</a></p> : null}
    </section>
  );
}
