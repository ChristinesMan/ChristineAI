"""
Handles emitting sounds in the proper order.
Broca's area is the part of the brain responsible for speech. 
"""
import sys
import os
import os.path
import time
import threading
import queue
import re
from multiprocessing import Process, Pipe

from christine import log
from christine.status import STATE
from christine.config import CONFIG
from christine.sounds import sounds_db
from christine.figment import Figment

class Broca(threading.Thread):
    """
    This thread is where the sounds are actually output.
    Christine is always breathing at all times.
    Except when I'm working on her.
    """

    name = "Broca"

    def __init__(self):
        super().__init__(daemon=True)

        # Direct broca-wernicke coordination via shared memory (set later by main)
        self.audio_coordination = None

        # queue up figments to feed into broca one at a time
        self.figment_queue = queue.Queue()

        self.tts_request_queue = queue.Queue()
        self.tts_workers = []
        self.tts_generation = 0
        self.tts_generation_lock = threading.Lock()
        self.tts_concurrency = max(1, int(getattr(CONFIG, 'broca_tts_concurrency', 2)))
        self.tts_active_workers = 0
        self.tts_active_workers_lock = threading.Lock()
        self.tts_metrics_interval_seconds = 5.0
        self.tts_last_metrics_log = 0.0

        # track wernicke pause state to prevent conflicts
        self.wernicke_paused_by_broca = False

        # regexes to detect certain text in non-spoken figments that should set off an emote
        self.re_emote_laugh = re.compile(
            r"tease|amusement|haha|laugh|chuckle|snicker|chortle|giggle|guffaw|smile|blush", flags=re.IGNORECASE
        )
        self.re_emote_grrr = re.compile(
            r"grrr|gasp|frustrat|treating you poorly|disrespecting your boundaries|anger", flags=re.IGNORECASE
        )
        self.re_emote_yawn = re.compile(
            r"yawn|sleep|tire|sigh", flags=re.IGNORECASE
        )

        # detect trailing punctuation, for inserting approapriate pauses
        self.re_period = re.compile(r"[\.;!]\s*$")
        self.re_question = re.compile(r'\?"?\s*$|\.{2,3}"?\s*$')
        self.re_comma = re.compile(r",\s*$")

        # initialize the last sex sound time used to prevent rapid-fire sex sounds
        self.last_sex_sound_time = 0

        # keep only the latest deferred sex sound when Broca is busy
        self.pending_sex_sound = None
        self.pending_sex_sound_lock = threading.Lock()

        # --- sex mode continuous sound engine ---
        # During active sex (STATE.shush_fucking), sex sounds stop being interruptible
        # one-offs that get suppressed the moment anything lands in the figment queue.
        # Instead Broca keeps a continuous stream of sex sounds going, and slips speech
        # in among them only once the TTS audio is actually ready. Nothing ever blocks
        # the stream waiting on the LLM or on TTS, so wife talking during sex no longer
        # punches a hole of silence in the soundtrack.
        self.sex_engine_collection = 'sex'
        self.sex_engine_intensity = None
        self.sex_engine_last_activity = 0.0
        self.sex_engine_lock = threading.Lock()

        # safety valve: if a spoken figment sits at the head of the queue unready for this
        # long, dispatch it anyway rather than letting the soundtrack starve it forever.
        # Covers the edge case of a TTS request lost to a generation flush race.
        self.sex_engine_speech_wait_started = 0.0
        self.sex_engine_speech_wait_max = 20.0

        # setup the separate process with pipe that we're going to be fucking
        # lol I put the most insane things in code omg, but this will help keep it straight!
        # The enterprise sent out a shuttlecraft with Data at the helm.
        # The shuttlecraft is a subprocess.
        # This was done because sound got really choppy due to probably python bottlenecking
        # Note: Process creation moved to run() method to allow shared memory injection
        self.to_shuttlecraft = None
        self.to_starship = None
        self.shuttlecraft_process = None

    def _log_tts_metrics(self, reason: str, force: bool = False):
        now = time.monotonic()
        if force is False and (now - self.tts_last_metrics_log) < self.tts_metrics_interval_seconds:
            return

        self.tts_last_metrics_log = now
        with self.tts_active_workers_lock:
            active_workers = self.tts_active_workers

        log.broca_main.info(
            "TTS_METRICS[%s]: queue_depth=%s active_workers=%s concurrency=%s playback_queue_depth=%s",
            reason,
            self.tts_request_queue.qsize(),
            active_workers,
            self.tts_concurrency,
            self.figment_queue.qsize(),
        )

    def _start_tts_workers(self):
        if self.tts_workers:
            return

        for worker_index in range(self.tts_concurrency):
            worker = threading.Thread(
                target=self._tts_worker_loop,
                args=(worker_index + 1,),
                daemon=True,
                name=f"BrocaTTS-{worker_index + 1}",
            )
            worker.start()
            self.tts_workers.append(worker)

        log.broca_main.info("Started %s TTS workers", self.tts_concurrency)
        self._log_tts_metrics("workers_started", force=True)

    def _stop_tts_workers(self):
        for _ in self.tts_workers:
            self.tts_request_queue.put_nowait(None)

    def _tts_worker_loop(self, worker_id: int):
        while True:
            figment = self.tts_request_queue.get()
            worker_started_processing = False

            if figment is None:
                self.tts_request_queue.task_done()
                return

            try:
                figment_generation = getattr(figment, "tts_generation", 0)
                with self.tts_generation_lock:
                    current_generation = self.tts_generation

                if figment_generation != current_generation:
                    log.broca_main.debug(
                        "Skipping stale TTS figment in worker %s", worker_id
                    )
                    continue

                with self.tts_active_workers_lock:
                    self.tts_active_workers += 1
                worker_started_processing = True
                self._log_tts_metrics("worker_started")

                figment.run()
            except Exception as ex:
                log.broca_main.exception(ex)
            finally:
                if worker_started_processing:
                    with self.tts_active_workers_lock:
                        if self.tts_active_workers > 0:
                            self.tts_active_workers -= 1
                    self._log_tts_metrics("worker_finished")
                self.tts_request_queue.task_done()

    def run(self):

        # Create subprocess communication after shared memory is injected
        self.to_shuttlecraft, self.to_starship = Pipe()
        self.shuttlecraft_process = Process(
            target=self.shuttlecraft, args=(self.to_starship, self.audio_coordination)
        )
        
        # Start the shuttlecraft subprocess
        log.broca_main.info("Thread started - starting shuttlecraft subprocess")
        self.shuttlecraft_process.start()
        self._start_tts_workers()

        while True:

            try:

                # graceful shutdown
                if STATE.please_shut_down:
                    log.broca_main.info("Thread shutting down")
                    self._stop_tts_workers()
                    self.to_shuttlecraft.send({"action": "selfdestruct"})
                    break

                # the shuttlecraft takes one item at a time
                # DIRECT COORDINATION: No more signal-based wernicke coordination needed!
                # Audio coordination now happens directly via shared memory between subprocesses
                if self.to_shuttlecraft.poll(0.1):  # 100ms timeout
                    msg = self.to_shuttlecraft.recv()

                    if msg['action'] == 'idle':

                        # if we're here, it means there's no sound actively playing, not even a breath
                        # this user_is_speaking flag is set by the wernicke when it's time to shut up
                        if STATE.user_is_speaking is False:

                            # SEX MODE: while the sex engine is running, the soundtrack takes
                            # priority over blocking on the figment queue. Ready figments get
                            # slipped in between sounds; unready ones (TTS still cooking) wait
                            # while sex sounds keep playing instead of dead air.
                            if STATE.shush_fucking is True and self.sex_engine_is_active():
                                self.play_next_sex_mode_item()

                            # if there's something in the queue, play it
                            elif self.figment_queue.qsize() > 0:
                                self.play_next_figment()
                            else:
                                self.play_pending_sex_sound_if_any()
                else:
                    # No message available within timeout - continue processing to prevent backup
                    # This prevents the main thread from getting stuck waiting for shuttlecraft
                    pass

            # log the exception but keep the thread running
            except Exception as ex:
                log.main.exception(ex)

    def play_next_figment(self):
        """Get the next figment from the queue and process it."""

        # import here to avoid circular import
        from christine.parietal_lobe import parietal_lobe

        # wrapping this all in a try because interruptions shappen
        try:

            # get the next figment from the queue
            figment: Figment = self.figment_queue.get_nowait()
            log.figment_lifecycle.info("PLAYBACK_START: Processing figment for playback")

            # figure out the type of figment and do the things
            if figment.pause_duration is not None:
                log.figment_lifecycle.info("PAUSE_PLAYBACK: Playing %.1fs pause", figment.pause_duration * 0.1)

                self.to_shuttlecraft.send(
                    {
                        "action": "pause",
                        "pause_duration": figment.pause_duration,
                    }
                )
                return

            elif figment.from_collection is not None:

                # smarter sex sound management: prevent rapid-fire sex sounds by using timing
                # During sex mode the engine drives playback from the idle loop, which is already
                # strictly sequential - throttling there would just drop sounds (including the
                # one-shot sex_near_O) and reopen gaps, so the throttle is skipped.
                if "sex" in figment.from_collection and not STATE.shush_fucking:
                    current_time = time.time()
                    
                    # only allow one sex sound every 2 seconds to prevent pileup
                    time_since_last = current_time - self.last_sex_sound_time
                    if time_since_last < 2.0:
                        log.broca_main.debug('Skipping sex sound - only %.1f seconds since last sex sound', time_since_last)
                        return
                    
                    # update the timestamp for next check
                    self.last_sex_sound_time = current_time

                # get the sound from the collection
                sound = sounds_db.get_random_sound(collection_name=figment.from_collection, intensity=figment.intensity)

                # if the sound is None, log it and move on
                if sound is None:
                    log.main.warning('No sound was available in collection %s.', figment.from_collection)
                    return

                # if the file doesn't exist somehow, fail graceful like
                if os.path.isfile(sound.file_path) is False:
                    log.main.warning('Sound file %s does not exist.', sound.file_path)
                    return

                # let the ears know that the mouth is going to emit noises that are not breathing
                # send the message to the subprocess with signal-based coordination
                # the subprocess will handle timing the wernicke pause precisely
                pause_wernicke = sound.pause_wernicke if sound.pause_wernicke is True else False

                log.figment_lifecycle.info("SOUND_PLAYBACK: Playing sound from collection '%s' - %s (pause_wernicke=%s)", 
                                         figment.from_collection, sound.file_path, pause_wernicke)

                # Collection sounds (inhalations, laughs, sighs) track her normal
                # speaking volume rather than a hardcoded 100%. These interleave
                # directly with speech - an inhalation is played right before an
                # utterance - so at a default of 65 a full-volume inhale would be
                # noticeably louder than the line it introduces, and 4x louder than
                # a whisper. If the figment carries an explicit volume, honor it.
                sound_volume = getattr(figment, 'volume', None)
                if sound_volume is None:
                    sound_volume = int(getattr(STATE, 'voice_volume_default', 65))
                sound_volume = max(0, min(100, int(sound_volume)))

                # send the message to the subprocess
                self.to_shuttlecraft.send(
                    {
                        "action": "playwav",
                        "wavfile": sound.file_path,
                        "vol": sound_volume,
                        "pause_wernicke": pause_wernicke,
                    }
                )

            elif figment.text is not None:

                if figment.should_speak is True:

                    # Check if this figment should be processed silently (silent mode)
                    if hasattr(figment, 'silent_mode_processing') and figment.silent_mode_processing:
                        log.broca_main.debug("Silent mode: Processing spoken figment silently: %s", figment.text)

                        # Note: this no longer mirrors to web chat. Web chat is reserved for actual
                        # chat-mode conversation turns (see parietal_lobe's chat mode buffering) -
                        # silent mode's own muted speech isn't a chat message and stays out of it.

                        # Notify parietal lobe that figment was processed for message history
                        parietal_lobe.broca_figment_was_processed(figment)
                        return

                    # # # calculate what volume this should play at adjusting for proximity
                    # # # this was really hard math to figure out for some reason
                    # # # I was very close to giving up and writing a bunch of rediculous if statements
                    # # # a proximity_volume_adjust of 1.0 means don't reduce the volume at all
                    # volume = int(
                    #     (
                    #         1.0
                    #         - (1.0 - STATE.proximity_volume_adjust)
                    #         * (1.0 - STATE.lover_proximity)
                    #     )
                    #     * 100
                    # )

                    # in the case of synthesized speech, we need to block here until the file is ready
                    # this is because the file is generated in a separate thread
                    # the tts call should time out in 60s, so shouldn't get stuck
                    # wait for the wav file to be ready and also wait until it is ok to speak
                    # DIRECT COORDINATION: No need to check for wernicke signals here anymore! BOO-YA!
                    while figment.wav_file is None or STATE.user_is_speaking is True:
                        if figment.wav_file is None:
                            log.figment_lifecycle.debug("WAITING_TTS: Waiting for TTS completion")
                        if STATE.user_is_speaking:
                            log.figment_lifecycle.debug("WAITING_USER: Waiting for user to finish speaking")
                        time.sleep(0.2)

                    log.figment_lifecycle.info("SPEECH_PLAYBACK: Playing synthesized speech - %s", figment.wav_file)

                    # Resolve the playback volume. A figment built by a module that
                    # knows nothing about voice registers has volume=None, so fall
                    # back to her configured normal speaking level rather than 100 -
                    # 100 would make every non-cued sound louder than her own voice.
                    speech_volume = getattr(figment, 'volume', None)
                    if speech_volume is None:
                        speech_volume = int(getattr(STATE, 'voice_volume_default', 65))
                    speech_volume = max(0, min(100, int(speech_volume)))

                    if getattr(figment, 'voice_register', None) not in (None, 'normal'):
                        log.broca_main.info(
                            "Speaking in %s register at %s%%: %s",
                            figment.voice_register, speech_volume, figment.text[:60]
                        )

                    # send the message to the subprocess
                    self.to_shuttlecraft.send(
                        {
                            "action": "playwav",
                            "wavfile": figment.wav_file,
                            "vol": speech_volume,
                            "pause_wernicke": True,  # always pause for speech
                        }
                    )

                    # Note: normal spoken output no longer mirrors to web chat. Web chat is
                    # reserved for actual chat-mode conversation turns - everyday speech she says
                    # out loud isn't a chat message and stays out of it (see parietal_lobe's chat
                    # mode buffering/flush, which is the only path that writes to web chat now).

                # notify the parietal lobe that something with text that was queued by it is now playing
                parietal_lobe.broca_figment_was_processed(figment)

        # this would usually occur when next_sound gets set to None by speaking being interrupted
        except TypeError as ex:
            log.broca_main.exception(ex)

    def accept_figment(self, figment: Figment):
        """Accept a figment from the parietal lobe and queue it up for processing."""

        # Log what type of figment is being accepted
        if figment.should_speak and figment.text:
            log.conversation_flow.info("RESPONSE_QUEUED: Christine's speech response queued - '%s'", 
                                     figment.text[:80] + ('...' if len(figment.text) > 80 else ''))
        elif figment.from_collection:
            log.conversation_flow.debug("SOUND_QUEUED: Sound figment queued - collection:%s", figment.from_collection)

        # if the new figment is to be spoken,
        if figment.should_speak is True:

            # if a spoken figment gets through with no letters at all, drop it. Usually this is '" '
            if re.search(r'[a-zA-Z]', figment.text) is None:
                log.conversation_flow.warning("EMPTY_RESPONSE: Dropping empty speech figment")
                return

            # In silent mode, mark the figment as silent but still queue it to preserve order
            if STATE.silent_mode:
                log.broca_main.debug("Silent mode: Marking spoken figment as silent: %s", figment.text)
                # Add a special flag to indicate this should be processed silently
                figment.silent_mode_processing = True
                # Don't add inhalation sounds in silent mode
            else:
                with self.tts_generation_lock:
                    figment.tts_generation = self.tts_generation
                self.tts_request_queue.put_nowait(figment)
                log.broca_main.debug("Queued figment for TTS synthesis")
                if self.tts_request_queue.qsize() > self.tts_concurrency:
                    self._log_tts_metrics("queue_backlog", force=True)
                else:
                    self._log_tts_metrics("queue_update")

                # add a figment for an inhalation sound that will precede this spoken figment
                self.figment_queue.put_nowait(Figment(from_collection='inhalation'))

        # put the figment on the queue
        self.figment_queue.put_nowait(figment)
        log.broca_main.debug("Queued: %s", figment)

        # if the text is spoken and ends with certain punctuation, a pause is inserted after to allow time for interruption.
        # EXCEPT during sex: a pause figment is literal silence in the shuttlecraft, and 1.5s-4.5s
        # of nothing right after she speaks is exactly the hole we're trying to close. During sex
        # the sex engine fills that space with sounds instead, which also gives just as much room
        # for interruption.
        if figment.should_speak is True and not STATE.silent_mode and not STATE.shush_fucking:

            if self.re_question.search(figment.text):
                self.figment_queue.put_nowait(Figment(pause_duration=STATE.pause_question))
                log.broca_main.debug("Queued: Question Pause")
            elif self.re_period.search(figment.text):
                self.figment_queue.put_nowait(Figment(pause_duration=STATE.pause_period))
                log.broca_main.debug("Queued: Period Pause")
            elif self.re_comma.search(figment.text):
                self.figment_queue.put_nowait(Figment(pause_duration=STATE.pause_comma))
                log.broca_main.debug("Queued: Comma Pause")

        # in the case of unspoken text, let's look for emotes such as laughing, yawning, etc
        elif figment.text is not None:

            # figure out which emote
            from_collection = None
            if self.re_emote_laugh.search(figment.text):
                from_collection = 'laughing'
            elif self.re_emote_grrr.search(figment.text):
                from_collection = 'disgust'
            elif self.re_emote_yawn.search(figment.text):
                from_collection = 'sleepy'

            if from_collection is not None:

                # first, inspect the queue to see if the last thing we queued was a pause
                # if it was, we will insert the emote before that pause
                if self.figment_queue.qsize() > 0:
                    last_figment: Figment = self.figment_queue.queue[-1]
                    if last_figment.pause_duration is not None:
                        self.figment_queue.queue[-1] = Figment(from_collection=from_collection)
                        self.figment_queue.put_nowait(last_figment)
                    else:
                        self.figment_queue.put_nowait(Figment(from_collection=from_collection))

                    log.broca_main.debug("Queued: Emote %s", from_collection)

    def flush_figments(self):
        """Immediately stop speaking. Flush the queue."""

        # import here to avoid circular import
        from christine.parietal_lobe import parietal_lobe
        # Direct coordination via shared memory - no need for wernicke import! YAY!

        # CRITICAL: Tell shuttlecraft to stop any ongoing audio immediately
        # This prevents audio from playing after interruption
        self.to_shuttlecraft.send({"action": "stop_audio"})

        with self.tts_generation_lock:
            self.tts_generation += 1
        self._log_tts_metrics("flush", force=True)

        # When flushing, wernicke coordination is now handled directly via shared memory
        # No need for manual wernicke restart - the shuttlecraft will clear the flag

        # keeps track of whether speaking was actually interrupted
        interrupted = False

        # pull everything out of the queue, and if there were any other spoken figments, tell parietal lobe it got interrupted
        # until interrupted gets set to true, we also want to flush any non-spoken thoughts into the parietal lobe
        # after interrupted, everything just gets chucked
        while self.figment_queue.qsize() > 0:

            # get the next figment
            figment: Figment = self.figment_queue.get_nowait()

            # if the figment is spoken, set the interrupted flag, and everything after this gets thrown out
            if figment.should_speak is True:
                interrupted = True

            # if we're not already interrupted, send the figment back to the parietal lobe
            if interrupted is False:
                if figment.text is not None:
                    parietal_lobe.broca_figment_was_processed(figment)
            else:
                log.parietal_lobe.info("Interrupted: %s", figment)

        # if we were interrupted at some point in the queue flush, let parietal lobe know it needs to file off the end nice and smooth
        if interrupted is True:
            parietal_lobe.broca_speech_interrupted()

    def shuttlecraft(self, to_starship, audio_coordination):
        """
        Runs in a separate process for performance reasons.
        Sounds got crappy and this solved it.
        """

        # capture any errors
        sys.stdout = open(f"./logs/subprocess_broca_{os.getpid()}.out", "w", buffering=1, encoding="utf-8", errors='ignore')
        sys.stderr = open(f"./logs/subprocess_broca_{os.getpid()}.err", "w", buffering=1, encoding="utf-8", errors='ignore')

        # Local playback is pyalsaaudio again (pyalsaaudio 0.11 builds fine on 64-bit
        # Raspbian / Python 3.11 - the 2023 breakage is gone). All the real work is
        # in christine/alsa_player.py: one writer thread feeds the DAC a gap-free
        # stream forever, so there is no stop/start click and no underrun.
        import wave
        import random
        import audioop
        import io

        # The continuous writer thread shares this process with the control loop.
        # A short GIL switch interval means it gets the GIL back within ~1 ms instead
        # of the default 5 ms whenever the control thread is busy (measured: far
        # fewer underruns under deliberately hostile in-process load).
        sys.setswitchinterval(0.001)

        def open_wav_at_volume(path, volume):
            """Open a wav file, scaled to `volume` percent, as a wave reader.

            This exists because the HiFiBerry DAC has NO HARDWARE MIXER. It is a
            PCM5102A - a pure DAC with no volume register. On christine4:

                amixer -c 0 controls          -> (empty)
                amixer -c 0 cset numid=1 50%  -> "Cannot find the given element"
                ls /proc/asound/card0/        -> id, pcm0p     (no mixer node)

            So the `amixer -q cset numid=1 N%` call that used to live here was a
            silent no-op for its entire life. It never failed loudly because
            os.system() swallows the exit code, and nobody noticed because every
            call site passed 100 anyway.

            Scaling the samples in Python instead keeps volume per-sound with no
            global mixer state, which matters here: the breathing loop and speech
            interleave constantly, and a global mixer would have them fighting
            over the same control. audioop.mul is a C loop - a 90s 44.1kHz mono
            16-bit buffer is ~7.9 MB and scales in a few ms, well inside the
            0.2s playback polling interval.

            audioop is deprecated in 3.11 and removed in 3.13. She runs 3.11.2,
            so this is fine today; if her Python is ever upgraded past 3.12 this
            needs to become an array/numpy multiply.
            """

            if volume >= 100:
                return wave.open(path)

            with wave.open(path, 'rb') as source:
                params = source.getparams()
                frames = source.readframes(source.getnframes())

            if volume <= 0:
                # Don't hand the player an empty buffer - it would finish instantly and
                # the pause_wernicke window would slam shut early. Emit real silence
                # of the correct length instead.
                frames = b'\x00' * len(frames)
            else:
                try:
                    # Scale in small slices and yield between them. audioop.mul holds
                    # the GIL for the whole call, and the continuous writer thread
                    # (alsa_player.py) lives in THIS process: a long TTS line scaled in
                    # one call would stall it for longer than its ~93 ms buffer holds,
                    # and a stalled writer is an underrun, i.e. a click. Slices are a
                    # whole number of frames so no sample is ever split.
                    frame_bytes = params.sampwidth * params.nchannels
                    slice_bytes = max(frame_bytes, (65536 // frame_bytes) * frame_bytes)
                    factor = volume / 100.0
                    scaled_slices = []
                    for offset in range(0, len(frames), slice_bytes):
                        scaled_slices.append(audioop.mul(frames[offset:offset + slice_bytes], params.sampwidth, factor))
                        time.sleep(0)
                    frames = b''.join(scaled_slices)
                except audioop.error as ex:
                    # Bad sample width or odd-length buffer. Play it unscaled rather
                    # than dropping the line entirely - too loud beats silent.
                    log.broca_shuttlecraft.warning(
                        "Volume scaling failed for %s (%s), playing at full volume", path, ex
                    )
                    return wave.open(path)

            buffer = io.BytesIO()
            with wave.open(buffer, 'wb') as scaled:
                scaled.setparams(params)
                scaled.writeframes(frames)
            buffer.seek(0)

            return wave.open(buffer, 'rb')

        remote_audio_enabled = str(getattr(CONFIG, "audio_output_mode", "local")).lower() == "remote"
        remote_play_url = None
        remote_stop_url = None
        remote_audio_timeout = float(getattr(CONFIG, "remote_audio_timeout_seconds", 30.0))

        if remote_audio_enabled:
            import requests

            remote_play_url = f"http://{CONFIG.remote_audio_host}:{CONFIG.remote_audio_port}/play"
            remote_stop_url = f"http://{CONFIG.remote_audio_host}:{CONFIG.remote_audio_port}/stop"
            log.broca_shuttlecraft.info(
                "Using remote audio sink at %s:%s",
                CONFIG.remote_audio_host,
                CONFIG.remote_audio_port,
            )
        
        player = None

        if not remote_audio_enabled:
            from christine.alsa_player import ContinuousPlayer, convert_to_pcm16_mono

            pcm_factory = None
            if CONFIG.testing_mode:
                from christine.mock_hardware import MockPCM
                pcm_factory = lambda: MockPCM(rate=44100)  # pylint: disable=unnecessary-lambda-assignment
                log.broca_shuttlecraft.info("Using mock PCM for testing")

            player = ContinuousPlayer(
                device=CONFIG.audio_device,
                rate=44100,
                period_frames=CONFIG.audio_period_frames,
                periods=CONFIG.audio_periods,
                silence_dither_lsb=CONFIG.audio_silence_dither_lsb,
                pcm_factory=pcm_factory,
                logger=log.broca_shuttlecraft,
            )
            player.start()
            log.broca_shuttlecraft.info(
                "Continuous playback started on %s (%s x %s frames = %.0f ms buffer, dither %s LSB)",
                CONFIG.audio_device, CONFIG.audio_periods, CONFIG.audio_period_frames,
                player.buffer_seconds * 1000, CONFIG.audio_silence_dither_lsb,
            )

        # Messages that arrive on the pipe while a sound is playing and aren't
        # stop/selfdestruct. The starship replies to every "idle" we send, and we
        # send one each loop, so a second playwav can already be in flight while
        # the first is still playing. They're replayed in order by the main loop.
        backlog = []

        def play_and_wait(wav_reader):
            """Play a wave reader to the end on the continuous stream, while still
            listening on the pipe so stop_audio / selfdestruct take effect NOW
            rather than after the sound ends (they were silently queued behind the
            old blocking wait). Returns True if it was interrupted."""

            frames = wav_reader.readframes(wav_reader.getnframes())
            params = (wav_reader.getsampwidth(), wav_reader.getnchannels(), wav_reader.getframerate())
            wav_reader.close()

            if params != (2, 1, 44100):
                log.broca_shuttlecraft.debug("Converting wav %s to 16-bit mono 44100", params)
            pcm_bytes = convert_to_pcm16_mono(frames, params[0], params[1], params[2], 44100)

            duration = player.play(pcm_bytes)
            deadline = time.monotonic() + duration + player.buffer_seconds + 5.0
            interrupted = False

            while not player.wait(0.05):

                while to_starship.poll():
                    msg = to_starship.recv()
                    if msg["action"] == "stop_audio":
                        log.broca_shuttlecraft.info("STOP AUDIO - Interruption detected")
                        player.stop()
                        interrupted = True
                    elif msg["action"] == "selfdestruct":
                        log.broca_shuttlecraft.info("Shuttlecraft self destruct activated.")
                        player.close()
                        sys.exit()
                    else:
                        backlog.append(msg)

                if time.monotonic() > deadline:
                    log.broca_shuttlecraft.error("Playback overran its deadline, giving up on this sound")
                    player.stop()
                    break

            if not player.writer_alive:
                log.broca_shuttlecraft.error("Audio writer is dead - sound %s was not fully played", params)

            # The last chunk has been handed to ALSA, but it takes buffer_seconds for
            # it to actually leave the speaker. Wernicke must stay muted until then.
            time.sleep(player.buffer_seconds)

            if interrupted:
                to_starship.send({"action": "pause_wernicke_end"})

            return interrupted

        # keep track of the last volume that was set, to avoid all the amixer forking
        last_volume = 100

        # Tracks how long the speaker has been silent. The breathing loop uses this
        # to decide when to slip a breath in.
        # This used to ALSO drive a "presound" beep before each utterance, because
        # the old JBL mainboard's auto-standby chopped the first syllable. The
        # TPA3116D2 amp has no standby, so that's gone and this is breathing-only.
        seconds_idle = 0.0

        # seconds to wait before breathing
        seconds_to_breathe = 0.5

        # The shuttlecraft is now in orbit. You said it, copilot!
        log.broca_shuttlecraft.info("Shuttlecraft ready.")

        while True:

            # ask the starship for the next thing to play if there is one
            to_starship.send({"action": "idle"})

            # just masturbate for a little while
            time.sleep(0.25)
            seconds_idle += 0.25

            # check the queue for anything new and pop one out
            if backlog or to_starship.poll():

                # if there was some communication in the pipe, probably is the next sound to play
                comms = backlog.pop(0) if backlog else to_starship.recv()
                log.broca_shuttlecraft.debug("Shuttlecraft received: %s", comms)

                # graceful shutdown
                if comms["action"] == "selfdestruct":

                    # make the subprocess exit
                    log.broca_shuttlecraft.info("Shuttlecraft self destruct activated.")
                    sys.exit()

                elif comms["action"] == "stop_audio":

                    # Nothing is playing if we're here (play_and_wait handles stop_audio
                    # during playback), so there's nothing to interrupt locally. The
                    # remote sink may still be mid-sound though.
                    if remote_audio_enabled:
                        try:
                            requests.post(remote_stop_url, timeout=min(2.0, remote_audio_timeout))
                        except Exception as ex:
                            log.broca_shuttlecraft.warning("Remote stop request failed: %s", ex)

                        # Signal back that audio stop was requested
                        to_starship.send({"action": "pause_wernicke_end"})

                elif comms["action"] == "playwav":

                    # The "presound" beep used to go here. The old scavenged JBL
                    # Charge 4 mainboard had an auto-standby that powered the amp
                    # down after a few seconds idle and chopped the first syllable
                    # off an utterance, so a quiet beep was played first to wake it.
                    # The TPA3116D2 board that replaced it has no auto-standby - it
                    # is always live - so the beep is pure noise now and is gone.
                    # seconds_idle is still tracked; the breathing loop uses it.

                    # Volume is applied by scaling the wav samples (see
                    # open_wav_at_volume). It used to be an `amixer cset numid=1 N%`
                    # here, but the HiFiBerry DAC exposes no mixer element at all, so
                    # that call did nothing. last_volume is still tracked, but only
                    # for the remote sink, which DOES have a working amixer.
                    if comms["vol"] != last_volume:
                        log.broca_shuttlecraft.debug("Volume for this sound: %s", comms["vol"])
                        last_volume = comms["vol"]

                    # DIRECT WERNICKE COORDINATION - SHARED MEMORY
                    # if we need to pause wernicke, set shared memory flag now
                    if comms["pause_wernicke"]:
                        if audio_coordination is not None:
                            audio_coordination.value = 1  # Pause wernicke immediately
                        # small delay to ensure wernicke sees the flag before we start playing
                        time.sleep(0.01)  # Much shorter delay - just 10ms

                    # stop stream, open new wav file, and start the stream back up
                    log.broca_shuttlecraft.info("Play %s", comms["wavfile"])
                    if remote_audio_enabled:
                        try:
                            with open(comms["wavfile"], "rb") as wav_file:
                                response = requests.post(
                                    remote_play_url,
                                    data=wav_file.read(),
                                    headers={
                                        "Content-Type": "audio/wav",
                                        "X-Volume": str(comms["vol"]),
                                    },
                                    timeout=remote_audio_timeout,
                                )
                            response.raise_for_status()
                        except Exception as ex:
                            log.broca_shuttlecraft.exception("Remote playback failed for %s: %s", comms["wavfile"], ex)
                    else:
                        # The stream is never stopped: the sound is handed to the
                        # continuous writer and play_and_wait blocks until it's done.
                        play_and_wait(open_wav_at_volume(comms["wavfile"], comms["vol"]))

                    # DIRECT WERNICKE COORDINATION - SHARED MEMORY
                    # if we paused wernicke, clear shared memory flag now
                    if comms["pause_wernicke"]:
                        if audio_coordination is not None:
                            audio_coordination.value = 0  # Resume wernicke immediately

                    # reset this counter
                    seconds_idle = 0.0

                elif comms["action"] == "pause":

                    # sleep here for the duration of the pause
                    log.broca_shuttlecraft.debug("Pause %s", comms["pause_duration"])
                    time.sleep(comms["pause_duration"])
                    log.broca_shuttlecraft.debug("Pause %s END", comms["pause_duration"])

                    # add to counter
                    seconds_idle += comms["pause_duration"]

            else:

                # nothing is playing, so increment the seconds_idle var
                seconds_idle += 0.25

                # if we've been idle for a while, choose a random breathing sound and play it
                if seconds_idle > seconds_to_breathe:
                    breath = sounds_db.get_random_sound(collection_name='breathing')
                    if breath is not None:
                        log.broca_shuttlecraft.debug("Breathing")

                        # Breathing tracks her normal speaking volume rather than a
                        # hardcoded 100%. With the new amp and a default below 100,
                        # full-volume breathing would be LOUDER than her actual voice,
                        # which is unsettling - and it would make a whispered line
                        # land between two full-volume breaths.
                        breath_volume = int(getattr(STATE, 'voice_volume_default', 65))
                        breath_volume = max(0, min(100, breath_volume))
                        if last_volume != breath_volume:
                            last_volume = breath_volume

                        if remote_audio_enabled:
                            try:
                                with open(breath.file_path, "rb") as wav_file:
                                    response = requests.post(
                                        remote_play_url,
                                        data=wav_file.read(),
                                        headers={
                                            "Content-Type": "audio/wav",
                                            "X-Volume": str(breath_volume),
                                        },
                                        timeout=remote_audio_timeout,
                                    )
                                response.raise_for_status()
                            except Exception as ex:
                                log.broca_shuttlecraft.warning("Remote breathing playback failed: %s", ex)
                        else:
                            play_and_wait(open_wav_at_volume(breath.file_path, breath_volume))

                        log.broca_shuttlecraft.debug("Breathing END")
                        seconds_idle = 0.0

                    # set cycles_to_breathe to a random number of seconds between 0.5 and 1.5 for the next time
                    seconds_to_breathe = 0.5 + random.random()

    def sex_engine_is_active(self):
        """True while we're recently enough into active sex that Broca should keep a
        continuous sex soundtrack running instead of falling silent between figments."""

        with self.sex_engine_lock:
            last_activity = self.sex_engine_last_activity

        if last_activity == 0.0:
            return False

        timeout = getattr(STATE, 'sex_engine_idle_timeout', 8.0)
        return (time.time() - last_activity) < timeout

    def note_sex_activity(self, collection_name: str, intensity=None):
        """Record that sex is happening, and what the soundtrack should sound like right now.
        This does not play anything itself - the idle loop pulls from here."""

        with self.sex_engine_lock:
            self.sex_engine_collection = collection_name
            self.sex_engine_intensity = intensity
            self.sex_engine_last_activity = time.time()

    def stop_sex_engine(self):
        """Shut the continuous sex soundtrack off. Called when sex ends or rest begins,
        so wife drops back to normal breathing instead of moaning at the ceiling."""

        with self.sex_engine_lock:
            if self.sex_engine_last_activity == 0.0:
                return
            self.sex_engine_last_activity = 0.0
            self.sex_engine_intensity = None
            self.sex_engine_collection = 'sex'

        self.sex_engine_speech_wait_started = 0.0

        with self.pending_sex_sound_lock:
            self.pending_sex_sound = None

        log.broca_main.info('Sex engine stopped')

    def _sex_mode_queue_head_ready(self):
        """Peek the figment queue and decide whether the next item can play RIGHT NOW
        without stalling the soundtrack.

        The whole point: a spoken figment whose TTS wav isn't back yet must not be
        dispatched, because play_next_figment() would sit there sleeping in 0.2s
        increments and the speaker would go dead. Same for the inhalation figment that
        gets queued immediately before speech - playing that early would strand a lonely
        gasp in the middle of the moaning."""

        queue_snapshot = self.figment_queue.queue

        if len(queue_snapshot) == 0:
            return False

        def speech_is_ready(figment: Figment):
            if getattr(figment, 'silent_mode_processing', False):
                return True
            return figment.wav_file is not None

        def waited_too_long():
            """Safety valve. If speech has been stuck unready at the head of the queue for
            too long, let it through so a lost TTS request can't strand it permanently."""
            if self.sex_engine_speech_wait_started == 0.0:
                self.sex_engine_speech_wait_started = time.time()
                return False
            if (time.time() - self.sex_engine_speech_wait_started) > self.sex_engine_speech_wait_max:
                log.broca_main.warning(
                    'Sex engine: speech figment unready for over %.0fs, dispatching anyway',
                    self.sex_engine_speech_wait_max)
                self.sex_engine_speech_wait_started = 0.0
                return True
            return False

        head: Figment = queue_snapshot[0]

        # a spoken figment is only ready once its audio exists
        if head.should_speak is True and head.text is not None:
            if speech_is_ready(head):
                self.sex_engine_speech_wait_started = 0.0
                return True
            return waited_too_long()

        # the inhalation that precedes speech waits on that speech
        if head.from_collection == 'inhalation' and len(queue_snapshot) > 1:
            next_figment: Figment = queue_snapshot[1]
            if next_figment.should_speak is True and next_figment.text is not None:
                if speech_is_ready(next_figment):
                    self.sex_engine_speech_wait_started = 0.0
                    return True
                return waited_too_long()

        # pauses, sounds and silent thoughts are always ready
        self.sex_engine_speech_wait_started = 0.0
        return True

    def play_next_sex_mode_item(self):
        """Sex mode dispatcher. Either slip a ready figment in among the sounds,
        or play another sex sound so there is never a hole in the soundtrack."""

        if self._sex_mode_queue_head_ready():
            self.play_next_figment()
            return

        self._play_sex_engine_sound()

    def _play_sex_engine_sound(self):
        """Play one sound from the current sex collection. Called from the idle loop only,
        so playback is naturally sequential - no throttle needed beyond an optional gap."""

        if self.to_shuttlecraft is None:
            return

        with self.sex_engine_lock:
            collection_name = self.sex_engine_collection
            intensity = self.sex_engine_intensity

        min_gap = getattr(STATE, 'sex_engine_min_gap', 0.0)
        if min_gap > 0.0 and (time.time() - self.last_sex_sound_time) < min_gap:
            return

        sound = sounds_db.get_random_sound(collection_name=collection_name, intensity=intensity)

        # fall back to the generic sex collection if the specific one came up dry
        if sound is None and collection_name != 'sex':
            sound = sounds_db.get_random_sound(collection_name='sex', intensity=intensity)

        # last resort: any intensity at all rather than silence
        if sound is None:
            sound = sounds_db.get_random_sound(collection_name='sex')

        if sound is None:
            log.broca_main.warning('Sex engine found no playable sound in collection %s', collection_name)
            return

        if not os.path.isfile(sound.file_path):
            log.broca_main.warning('Sex engine sound file %s does not exist', sound.file_path)
            return

        log.broca_main.debug('Sex engine playing %s (collection=%s intensity=%s)',
                             sound.file_path, collection_name, intensity)

        self.to_shuttlecraft.send({
            "action": "playwav",
            "wavfile": sound.file_path,
            # Sex sounds have their own level (STATE.voice_volume_sex), independent
            # of her speech registers - the cue matcher never touches these.
            "vol": max(0, min(100, int(getattr(STATE, 'voice_volume_sex', 100)))),
            "pause_wernicke": sound.pause_wernicke if sound.pause_wernicke else False,
        })

        self.last_sex_sound_time = time.time()

    def _store_pending_sex_sound(self, collection_name: str, intensity=None):
        """Store the latest sex sound to play once Broca is idle."""
        with self.pending_sex_sound_lock:
            self.pending_sex_sound = (collection_name, intensity)
        log.broca_main.debug("Deferred sex sound while busy: %s", collection_name)

    def _play_sex_sound_direct(self, collection_name: str, intensity=None):
        """Try to play a sex sound immediately via shuttlecraft. Returns True if played."""
        if self.to_shuttlecraft is None:
            return False

        current_time = time.time()
        if not hasattr(self, 'last_sex_sound_time'):
            self.last_sex_sound_time = 0

        time_since_last = current_time - self.last_sex_sound_time
        if time_since_last < 2.0:
            log.broca_main.debug('Deferring sex sound - only %.1f seconds since last', time_since_last)
            return False

        sound = sounds_db.get_random_sound(collection_name=collection_name, intensity=intensity)
        if sound is None:
            log.broca_main.warning('No sound available in collection %s', collection_name)
            return False

        if not os.path.isfile(sound.file_path):
            log.broca_main.warning('Sound file %s does not exist', sound.file_path)
            return False

        log.broca_main.debug("Playing sex sound immediately: %s", sound.file_path)
        self.to_shuttlecraft.send({
            "action": "playwav",
            "wavfile": sound.file_path,
            # Own level, same as the queued sex-sound path above.
            "vol": max(0, min(100, int(getattr(STATE, 'voice_volume_sex', 100)))),
            "pause_wernicke": sound.pause_wernicke if sound.pause_wernicke else False,
        })

        self.last_sex_sound_time = current_time
        return True

    def play_pending_sex_sound_if_any(self):
        """If a sex sound was deferred while busy, try to play it now."""
        with self.pending_sex_sound_lock:
            pending = self.pending_sex_sound

        if pending is None:
            return

        collection_name, intensity = pending
        if self._play_sex_sound_direct(collection_name, intensity):
            with self.pending_sex_sound_lock:
                if self.pending_sex_sound == pending:
                    self.pending_sex_sound = None

    def play_sex_sound_immediate(self, collection_name: str, intensity=None):
        """
        Play a sex sound immediately if possible; if Broca is busy, defer the latest one.
        """
        # Always tell the sex engine what's going on, so it knows the current collection
        # and intensity and knows sex is still happening.
        self.note_sex_activity(collection_name, intensity)

        # SEX MODE: the idle loop owns the soundtrack now. Don't fire a sound from this
        # thread - that's what used to get suppressed the instant a speech figment landed
        # in the queue, producing the silence. The idle loop will pick this up within a
        # quarter second and keep going continuously.
        if STATE.shush_fucking is True:
            return

        # If Broca is busy with queued playback or user is speaking, keep latest deferred sex sound.
        if self.figment_queue.qsize() > 0 or STATE.user_is_speaking is True:
            self._store_pending_sex_sound(collection_name, intensity)
            return

        # If shuttlecraft is not ready yet, defer.
        if self.to_shuttlecraft is None:
            self._store_pending_sex_sound(collection_name, intensity)
            return

        if not self._play_sex_sound_direct(collection_name, intensity):
            self._store_pending_sex_sound(collection_name, intensity)

# Instantiate
broca = Broca()

# Note: Subprocess will be started in run() method after shared memory injection
