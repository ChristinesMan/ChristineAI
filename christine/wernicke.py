"""
Handles hearing.

Light sensors used to arrive here. The old head embedded photoresistor readings
in the audio stream and this module unpacked them and pushed them into
christine.light. The new body has a camera in her forehead instead, and
christine.light polls christine.vision on its own thread. Do not wire light
back through the audio path.
"""
import sys
import os
import time
import threading
from multiprocessing import Process, Pipe

from christine import log
from christine.status import STATE
from christine.config import CONFIG
from christine.perception import Perception

class Wernicke(threading.Thread):
    """
    Wernicke is the name given to the brain area generally responsible for speech recognition.
    This is based on mic_vad_streaming.py, an example with the deepspeech chopped out and sent over wifi instead.
    Audio is captured, mixed, analyzed, and possibly sent over wifi for speech recognition.
    Audio classification is done on pi. Speech recognition is done on a server.
    The classifier will classify silence vs not silence in 0.25s chunks. I tried a VAD module and it ended up getting
    triggered all night long by the white noise generator. Poor girl blew out her memory and crashed with an OOM. So I made my own VAD.
    All the audio capture and voice recognition happens in a subprocess for performance reasons.
    This used to be a completely separate process but that would often fail to make a connection and probably not performant, either.

    Over the years I tried various speech recognition software. Deepspeech, windows 10 speech recognition using virtual audio cable, all failed.
    Then I found whisper and it works like a dream.
    """

    name = "Wernicke"
    runtime_setting_names = (
        "wernicke_mic_gain_db",
        "wernicke_padding_blocks",
        "wernicke_triggered_block_limit",
        "wernicke_triggered_continue_factor",
        "wernicke_cobra_trigger_prob",
        "wernicke_cobra_post_silence_blocks",
        "wernicke_webrtc_mode",
        "wernicke_webrtc_trigger_prob",
        "wernicke_webrtc_prob_window",
        "wernicke_webrtc_post_silence_blocks",
        "wernicke_silero_threshold",
        "wernicke_silero_start_blocks",
        "wernicke_silero_post_silence_blocks",
        "wernicke_silero_input_gain",
        "wernicke_pause_blocks_on_queue_full",
        "wernicke_min_voiced_blocks",
    )

    def __init__(self):
        super().__init__(daemon=True)

        # Direct broca-wernicke coordination via shared memory (set later by main)
        self.audio_coordination = None

        # setup the separate process with pipes for communication
        # So... Data, Riker, and Tasha beam down for closer analysis of an alien probe.
        # A tragic transporter accident occurs and Tasha gets... dollified.
        # Note: Process creation moved to run() method to allow shared memory injection
        self.to_away_team = None
        self.to_enterprise = None
        self.to_away_team_audio = None
        self.to_enterprise_audio = None
        self.away_team_process = None

    def _current_runtime_settings(self):
        """Collect runtime-adjustable Wernicke settings from STATE."""
        return {name: getattr(STATE, name) for name in self.runtime_setting_names}

    def push_runtime_settings(self):
        """Push current runtime settings to the away team subprocess."""
        if self.to_away_team is None:
            return

        self.to_away_team.send({
            "msg": "update_settings",
            "settings": self._current_runtime_settings(),
        })

    def run(self):

        # Create subprocess communication after shared memory is injected
        self.to_away_team, self.to_enterprise = Pipe()
        self.to_away_team_audio, self.to_enterprise_audio = Pipe()
        self.away_team_process = Process(
            target=self.away_team, args=(self.to_enterprise, self.to_enterprise_audio, self.audio_coordination)
        )
        
        # Start the subprocess first thing to save memory
        log.wernicke.info("Thread started - starting away team subprocess")
        self.away_team_process.start()

        # Push runtime tuning values immediately so subprocess starts with current settings.
        self.push_runtime_settings()

        # importing here to avoid circular imports
        from christine.skin import skin
        from christine.parietal_lobe import parietal_lobe
        from christine.sleep import sleep

        # Tracks the currently active speech perception from speaking_start until utterance end.
        new_perception = None

        # The subprocess starts off just spinning it's wheels, chucking away any audio data it gets
        # Because it seemed like having everything happen all at once caused high cpu, then it would have to catch up
        # So wait some time, then send the signal to start
        # but if there's no llm, then we don't want to start the audio processing
        time.sleep(30)
        while STATE.current_llm.name == "Nothing_LLM":
            time.sleep(5)
        self.audio_processing_start()

        while True:

            try:

                # graceful shutdown
                # this will attempt to close the serial port and shutdown gracefully
                # if the serial port fails to get closed properly, it often locks up
                if STATE.please_shut_down:
                    log.wernicke.info("Thread shutting down")
                    self.to_away_team.send({"msg": "shutdown"})
                    time.sleep(1)
                    break

                # This will block right here until the away team sends a message to the enterprise
                comm = self.to_away_team.recv()

                # This is just a message to let wife know that I am now speaking and to wait until I'm finished
                if comm["class"] == "speaking_start":
                    log.conversation_flow.info("USER_SPEECH_START: User began speaking - blocking Christine's speech")

                    # Any detected speech activity should gently raise wakefulness,
                    # even if perceptions are currently blocked.
                    #
                    # Do NOT bump while sleeping. The VAD fires on ambient noise
                    # (HVAC, room tone) and even her own breathing sounds, and each
                    # bump nudges wakefulness back toward the wake threshold — which
                    # causes the wake/sleep oscillation all night. Since new_perception
                    # blocks everything while asleep, this bump was the ONLY wake path,
                    # so gating it means she sleeps through quiet noise instead of
                    # surfacing every few minutes. She can still be woken by the gyro
                    # (being jostled), a light change, or an explicit web/Dora message.
                    if STATE.speech_activity_wakefulness_boost > 0.0 and not STATE.is_sleeping:
                        sleep.wake_up(STATE.speech_activity_wakefulness_boost)

                    if STATE.shush_fucking is False:
                        # set this to True so that broca waits until I'm done speaking
                        # unless we're fucking (trying this, might not work)
                        STATE.user_is_speaking = True

                    # instantiate an empty perception object to hold it's place in the queue
                    new_perception = Perception(audio_data=b'Wait_for_it')
                    log.conversation_flow.debug("PERCEPTION_CREATED: Placeholder perception object created")

                    # and send it over to the parietal lobe
                    # it is important to get the perception object in the queue as soon as possible
                    # even before the audio data is received
                    # to prevent wife from speaking before I have finished
                    accepted = parietal_lobe.new_perception(new_perception)
                    if not accepted:
                        new_perception = None

                    log.broca_main.debug("SpeakingStart")

                # the audio data contains embedded sensor data
                elif comm["class"] == "sensor_data":

                    skin.new_head_data(comm["touch"])
                    # Light no longer comes from here; see module docstring.

                # An utterance was collected but the VAD gate rejected it before
                # any STT call. Must be handled here, not ignored: a
                # speaking_start already fired, so there's a placeholder
                # perception in the queue and STATE.user_is_speaking is set.
                # Leaving those hanging would keep Broca muted until the next
                # real utterance.
                elif comm["class"] == "utterance_gated":
                    log.conversation_flow.info(
                        "STT_GATED: Utterance discarded before STT (%d voiced blocks < %d minimum)",
                        comm.get("voiced_blocks", 0), comm.get("min_voiced_blocks", 0)
                    )

                    if STATE.shush_fucking is False:
                        STATE.user_is_speaking = False

                    if new_perception is not None:
                        # Mark the placeholder complete with no user message.
                        new_perception.audio_data = None
                        new_perception.audio_result = ""
                        new_perception = None

                    # Feed the tuner so it can back the gate off if it's
                    # dropping too much.
                    try:
                        from christine.vad_tuner import vad_tuner
                        vad_tuner.record_gated()
                    except Exception as ex:
                        log.main.warning("Failed to record gated utterance: %s", ex)

                # Words from the speech recognition server
                elif comm["class"] == "utterance":
                    log.wernicke.info("Received complete utterance. Processing...")
                    log.conversation_flow.info("USER_SPEECH_END: Complete utterance received - starting speech-to-text")

                    # get audio data from the subprocess
                    audio_data = self.to_away_team_audio.recv_bytes()
                    log.conversation_flow.debug("AUDIO_RECEIVED: Audio data size: %d bytes", len(audio_data))

                    # If this utterance has no accepted perception placeholder,
                    # or if hearing is currently blocked/sleeping, skip STT API usage.
                    if (
                        new_perception is None
                        or STATE.is_sleeping is True
                        or STATE.perceptions_blocked is True
                    ):
                        log.conversation_flow.info(
                            "STT_SKIPPED: Skipping transcription (sleeping=%s, perceptions_blocked=%s, perception_accepted=%s)",
                            STATE.is_sleeping,
                            STATE.perceptions_blocked,
                            new_perception is not None,
                        )

                        # If user speaking was set but we're dropping this utterance,
                        # clear it immediately so Broca doesn't remain blocked.
                        if STATE.shush_fucking is False:
                            STATE.user_is_speaking = False

                        if new_perception is not None:
                            # Mark placeholder complete without any user message.
                            new_perception.audio_data = None
                            new_perception.audio_result = ""

                        new_perception = None
                        continue

                    # add the new audio data to the perception object created earlier
                    new_perception.audio_data = audio_data

                    # start the new perception's thread to get the speech-to-text going
                    new_perception.start()
                    log.conversation_flow.info("STT_PROCESSING: Speech-to-text processing started")
                    new_perception = None

                # The wernicke is not fucked up, yay
                elif comm["class"] == "wernicke_ok":
                    STATE.wernicke_ok = True

            # log the exception but keep the thread running
            except Exception as ex:
                log.main.exception(ex)

    def audio_recording_start(self, label):
        """
        Sends a message to the subprocess to start a recording, for collecting training data mostly
        """
        self.to_away_team.send({"msg": "start_recording", "label": label})

    def audio_recording_stop(self):
        """
        Stop a recording that has been started.
        """
        self.to_away_team.send({"msg": "stop_recording"})

    def audio_processing_stop(self):
        """
        Stop the processing of new audio data
        """
        log.wernicke.info("Stopped Wernicke processing")
        self.to_away_team.send({"msg": "stop_processing"})

    def audio_processing_start(self):
        """
        Start audio processing after it has been stopped
        """
        log.wernicke.info("Started Wernicke processing")
        self.to_away_team.send({"msg": "start_processing"})

    def audio_processing_pause(self, num_of_blocks):
        """
        Pause the processing of new audio data for a specified number of 0.032s blocks
        """
        log.wernicke.info("Pausing Wernicke processing for %s blocks", num_of_blocks)
        self.to_away_team.send({"msg": "pause_processing", "num_of_blocks": num_of_blocks})

    def start_eagle_enroll(self, name):
        """
        Start the eagle enrollment which records a profile for speaker id
        """
        log.wernicke.info("Start eagle enrollment for %s", name)
        self.to_away_team.send({"msg": "start_eagle_enroll", "name": name})

    def stop_eagle_enroll(self):
        """
        Stop the eagle enrollment process.
        """
        log.wernicke.info("Stop eagle enrollment")
        self.to_away_team.send({"msg": "stop_eagle_enroll"})

    def away_team(self, to_enterprise, to_enterprise_audio, audio_coordination):
        """
        This subprocess captures sound from a microphone
        """

        # capture any errors
        sys.stdout = open(f"./logs/subprocess_wernicke_{os.getpid()}.out", "w", buffering=1, encoding="utf-8", errors="ignore")
        sys.stderr = open(f"./logs/subprocess_wernicke_{os.getpid()}.err", "w", buffering=1, encoding="utf-8", errors="ignore")

        # imports that only the subprocess needs
        import audioop
        from collections import deque
        import queue
        import signal
        import struct
        from pydub import AudioSegment
        
        # Use mock hardware in testing mode
        if CONFIG.testing_mode:
            from christine.mock_hardware import Serial
            log.wernicke.info("Using mock serial port for testing")
        else:
            from serial import Serial
            
        # import numpy as np
        import pvcobra
        import webrtcvad

        # If we're recording, this holds the message from the enterprise containing file data. If not recording, contains None
        recording_state = None

        # Runtime-tunable audio/VAD settings. These can be updated over the control pipe.
        runtime_settings = {
            "wernicke_mic_gain_db": STATE.wernicke_mic_gain_db,
            "wernicke_padding_blocks": STATE.wernicke_padding_blocks,
            "wernicke_triggered_block_limit": STATE.wernicke_triggered_block_limit,
            "wernicke_triggered_continue_factor": STATE.wernicke_triggered_continue_factor,
            "wernicke_cobra_trigger_prob": STATE.wernicke_cobra_trigger_prob,
            "wernicke_cobra_post_silence_blocks": STATE.wernicke_cobra_post_silence_blocks,
            "wernicke_webrtc_mode": STATE.wernicke_webrtc_mode,
            "wernicke_webrtc_trigger_prob": STATE.wernicke_webrtc_trigger_prob,
            "wernicke_webrtc_prob_window": STATE.wernicke_webrtc_prob_window,
            "wernicke_webrtc_post_silence_blocks": STATE.wernicke_webrtc_post_silence_blocks,
            "wernicke_silero_threshold": STATE.wernicke_silero_threshold,
            "wernicke_silero_start_blocks": STATE.wernicke_silero_start_blocks,
            "wernicke_silero_post_silence_blocks": STATE.wernicke_silero_post_silence_blocks,
            "wernicke_silero_input_gain": STATE.wernicke_silero_input_gain,
            "wernicke_pause_blocks_on_queue_full": STATE.wernicke_pause_blocks_on_queue_full,
            "wernicke_min_voiced_blocks": STATE.wernicke_min_voiced_blocks,
        }

        # I want to be able to gracefully stop and start the cpu heavy tasks of audio classification, etc.
        # This starts False, and is flipped to true after some seconds to give pi time to catch up
        processing_state = False

        # This is to signal that the subprocess should close the serial port and shutdown
        shutdown = False

        # This is a queue where the audio data in 512 frame chunks inbound from the serial port gets put
        buffer_queue = queue.Queue(maxsize=60)

        # Send message to the main process
        def hey_honey(love):
            to_enterprise.send(love)

        # Send audio to the main process
        def hey_honey_audio(love):
            to_enterprise_audio.send_bytes(love)

        # setup signal handlers to attempt to shutdown gracefully
        def exit_gracefully(*args):
            nonlocal shutdown
            shutdown = True
            log.main.debug("The Wernicke AwayTeam caught kill signal. Args: %s", args)

        signal.signal(signal.SIGINT, exit_gracefully)
        signal.signal(signal.SIGTERM, exit_gracefully)

        class ReadHeadMicrophone(threading.Thread):
            """
            Thread for reading audio data from serial port and heaping it onto a queue
            """

            name = "ReadHeadMicrophone"

            def __init__(self):
                super().__init__()

                # this is the serial port coming in from the arduino that handles microphones and sensors
                self.serial_port_from_head = None

                # this allows processing to be paused for a number of blocks
                # if the buffer queue is full pause for a bit to let it catch up
                self.pause_processing = 0

            def run(self):

                nonlocal buffer_queue
                nonlocal processing_state
                nonlocal shutdown

                # delay for a bit at startup to let the CPU catch up
                time.sleep(20)

                # open the serial port
                log.wernicke.info("Opening serial port")
                self.serial_port_from_head = Serial(  # pylint: disable=no-member
                    "/dev/ttyACM0", baudrate=115200, exclusive=True
                )
                log.wernicke.info("Opened serial port")

                # keep track of the loop iteration because I want to do stuff with the sensor data only every 32nd block
                # this is because we used to use a much larger block size. Since that was reduced there are lots of unnecessary sensor updates
                loop_run = 0

                while True:

                    loop_run += 1

                    # attempt to shutdown normally
                    if shutdown:
                        log.wernicke.info("Closing serial port")
                        self.serial_port_from_head.close()
                        log.wernicke.info("Closed serial port")
                        return

                    # the arduino sketch is designed to embed into the 2048 bytes of audio data 11 bytes of sensor data at the start
                    # we read 11 + 2048 = 2059 bytes at a time.
                    # for some reason if I read 11, then do stuff, then read 2048, it never lines up, so, at length, I now read all at once
                    data = self.serial_port_from_head.read(2059)

                    # if we read the sensor data at the start of data, that means we're lined up
                    if data[0:6] == b"@!#?@!":

                        # extract sensor data from bytes
                        # new format: 6 byte header + 5 boolean touch sensors (1 byte each)
                        touch_sensor_data = [False] * 5
                        for i in range(0, 5):
                            pos = 6 + i
                            touch_sensor_data[i] = bool(data[pos])

                        # send sensor data to main process. Feel like I'm passing a football.
                        hey_honey(
                            {
                                "class": "sensor_data",
                                "touch": touch_sensor_data,
                            }
                        )

                    # if we did not encounter sensor data, that means we are not aligned, so read in some shit and flush it
                    else:

                        # Find the start of the sensor block
                        fucking_pos = data.find(b"@!#?@!")

                        # Here's where we start swearing.
                        if fucking_pos > 0:

                            log.wernicke.info("Adjusting audio stream by %s bytes", fucking_pos)
                            data = self.serial_port_from_head.read(fucking_pos)
                            log.wernicke.info("Adjust done")

                        else:
                            # It is theoretically possible for the sensor data to be cut off at the start or end
                            # So if we're not seeing it, read in and throw away some odd amount of bytes and it ought to be in the middle
                            # And this is exactly how it should work, but it often fucks up right here.
                            # So I'm going to try to fix it by disconnecting and reconnecting
                            # And.. it shappened again.
                            # I don't even know where it's getting stuck at. It always gets here 4 times, and then nothing.
                            # It did, however, just auto-recover using this method, so let's just jack up the delay
                            log.wernicke.info("No sensor data found. Ripping it out.")
                            self.serial_port_from_head.close()
                            time.sleep(15)
                            self.serial_port_from_head = Serial(  # pylint: disable=no-member
                                "/dev/ttyACM0", baudrate=115200, exclusive=True
                            )
                            log.wernicke.info("Shoved it back in.")

                        # continue to the start of the loop where we should be well adjusted
                        continue

                    # the wernicke is okay, everybody
                    if STATE.wernicke_ok is False:
                        STATE.wernicke_ok = True
                        hey_honey({"class": "wernicke_ok"})

                    # if we're currently processing, put audio data onto the queue, otherwise it gets thrown away
                    # DIRECT BROCA COORDINATION: Check shared memory flag for immediate pause
                    broca_audio_playing = audio_coordination.value if audio_coordination else 0
                    if processing_state is True and self.pause_processing <= 0 and broca_audio_playing == 0:
                        try:

                            # the audio data will be after the sensor data
                            buffer_queue.put(data[11:], block=False)

                        # if the queue is full, it's a sign I need to evaluate CPU usage, so full stop
                        # happens every day. I definitely need to pare it down, but also this should just pause for a while not just
                        # I dunno what past me means by happens everyday. She seems fine. In fact, she is so fine. Honey..
                        except queue.Full:
                            self.pause_processing = int(runtime_settings["wernicke_pause_blocks_on_queue_full"])
                            log.wernicke.warning("Buffer Queue FULL! Resting.")

                    else:

                        self.pause_processing -= 1

                        if self.pause_processing == 0:
                            log.wernicke.debug("Resuming processing")

        # instantiate and start the thread
        head_mic = ReadHeadMicrophone()
        head_mic.start()

        class CheckForMessages(threading.Thread):
            """Thread for checking the pipe from the main process for commands"""

            name = "CheckForMessages"

            def __init__(self):
                super().__init__(daemon=True)

            def run(self):
                nonlocal recording_state
                nonlocal processing_state
                nonlocal shutdown
                nonlocal buffer_queue

                while True:

                    # Check for messages with timeout so we can do safety checks
                    if to_enterprise.poll(1.0):  # 1 second timeout
                        comm = to_enterprise.recv()
                        log.wernicke.debug(comm)
                        if comm["msg"] == "start_recording":
                            recording_state = comm
                        elif comm["msg"] == "stop_recording":
                            recording_state = None
                        elif comm["msg"] == "start_processing":
                            processing_state = True
                            # CRITICAL: Flush buffer queue when starting to prevent processing 
                            # any stale audio that was captured while paused
                            # Clear the queue by draining all items
                            queue_size = buffer_queue.qsize()
                            for _ in range(queue_size):
                                try:
                                    buffer_queue.get_nowait()
                                except queue.Empty:
                                    break
                            log.wernicke.debug("Buffer queue flushed (%d items) on processing start", queue_size)
                        elif comm["msg"] == "stop_processing":
                            processing_state = False
                            # CRITICAL: Flush the buffer queue to prevent processing old audio
                            # when wernicke resumes after audio playback
                            # Clear the queue by draining all items
                            queue_size = buffer_queue.qsize()
                            for _ in range(queue_size):
                                try:
                                    buffer_queue.get_nowait()
                                except queue.Empty:
                                    break
                            log.wernicke.debug("Buffer queue flushed (%d items) on processing stop", queue_size)
                        elif comm["msg"] == "pause_processing":
                            head_mic.pause_processing = comm["num_of_blocks"]
                        elif comm["msg"] == "update_settings":
                            settings = comm.get("settings", {})
                            for key, value in settings.items():
                                if key in runtime_settings:
                                    runtime_settings[key] = value

                            log.wernicke.info("Updated runtime Wernicke settings: %s", settings)
                        elif comm["msg"] == "shutdown":
                            processing_state = False
                            shutdown = True
                            return

        # instantiate and start the thread
        messages_thread = CheckForMessages()
        messages_thread.daemon = True
        messages_thread.start()

        class AudioWithCobraVAD(object):
            """Handles audio input from the microphone and processes it using Cobra VAD."""

            def __init__(self):

                # get the key
                self.pv_key = CONFIG.wernicke_pv_key

                # no key, no vad, no service, no shoes, no shirt, no pants
                if self.pv_key is None:
                    log.main.warning('Pico Voice key not found.')
                    return

                # start the cobra vad
                log.wernicke.debug("Initializing cobra...")
                self.cobra = pvcobra.create(access_key=self.pv_key)

                # Voice-positive block count for the utterance being collected.
                # Same contract as the WebRTC collector so the STT gate in the
                # main loop works for either VAD.
                self.utterance_voiced_blocks = 0

            def read(self):
                """Return a block of audio data, blocking if necessary."""

                # There's a thread up there constantly popping stuff into this buffer queue
                nonlocal buffer_queue

                # first we get 2 channels from the serial port
                # frame size is 512, width is 16 bit, rate is 16000, channels is 2
                # so each block is 512 * 2 * 2 = 2048 bytes
                # then we split it into two mono channels, and take the second one, because that's her best ear
                # then we add 15 to the volume because the mics are really quiet
                # so this happens 31.25 times per second
                # which also means 0.032 seconds per block
                gain_db = int(runtime_settings["wernicke_mic_gain_db"])
                in_audio = (
                    AudioSegment(
                        data=buffer_queue.get(),
                        sample_width=2,
                        frame_rate=16000,
                        channels=2,
                    ).split_to_mono()[1] + gain_db
                )

                return in_audio.raw_data

            def collector(self):
                """Generator that yields series of consecutive audio blocks comprising each utterence, separated by yielding a single None.
                Example: (block, ..., block, None, block, ..., block, None, ...)
                            |---utterence---|        |---utterence---|
                """
                num_padding_blocks = int(runtime_settings["wernicke_padding_blocks"])
                ring_buffer = deque(maxlen=num_padding_blocks)

                # Parallel ring of the VAD verdict per padded block, so pre-roll
                # voiced blocks count toward the utterance total too.
                voiced_ring = deque(maxlen=num_padding_blocks)

                # triggered means we're currently seeing blocks that are not silent
                triggered = False

                # Limit the number of blocks accumulated to some sane amount, after I discovered minute-long recordings
                triggered_blocks = 0
                triggered_block_limit = int(runtime_settings["wernicke_triggered_block_limit"])

                # there's a spot below where I'll be using struct.unpack that uses this 513 byte long str
                # worried python's going to try to build the string over and over, so set it here and reuse
                unpack_string = '<'+'h'*512

                # at what probability should we start being triggered
                while True:
                    # forever read new blocks of audio data
                    desired_padding_blocks = int(runtime_settings["wernicke_padding_blocks"])
                    if desired_padding_blocks != ring_buffer.maxlen:
                        ring_buffer = deque(ring_buffer, maxlen=desired_padding_blocks)
                        voiced_ring = deque(voiced_ring, maxlen=desired_padding_blocks)

                    block = self.read()

                    # convert the 1 byte per element array into half as many 2 byte signed short ints
                    # took way too long to figure out the expected audio format for cobra
                    block_unpacked = struct.unpack(unpack_string, block)

                    # Sweep the leg.
                    block_prob = self.cobra.process(block_unpacked)
                    triggered_prob = float(runtime_settings["wernicke_cobra_trigger_prob"])
                    continue_factor = float(runtime_settings["wernicke_triggered_continue_factor"])
                    triggered_block_limit = int(runtime_settings["wernicke_triggered_block_limit"])

                    # NOT triggered
                    # when not triggered, it means we're not currently collecting audio for processing
                    if not triggered:
                        ring_buffer.append(block)
                        voiced_ring.append(block_prob >= triggered_prob * continue_factor)
                        if block_prob >= triggered_prob:
                            # whether we're triggered or not, immediately notify that lover is speaking
                            # timing is important
                            # if lover wasn't already speaking, notify they are now
                            hey_honey({"class": "speaking_start"})

                            log.wernicke.debug("triggered")
                            triggered_blocks = 1
                            triggered = True

                            # pre-roll voiced blocks count toward this utterance
                            self.utterance_voiced_blocks = sum(
                                1 for voiced in voiced_ring if voiced
                            )

                            # if we were just triggered, send all the past audio blocks that were in the queue and empty it
                            for stored_block in ring_buffer:
                                yield stored_block
                            ring_buffer.clear()
                            voiced_ring.clear()

                            # this is to track how many silent/ignore blocks we've had, so we can stop at some point
                            post_silence = int(runtime_settings["wernicke_cobra_post_silence_blocks"])

                    # TRIGGERED!
                    # when triggered, it means we are currently in the middle of an utterance and accumulating it into a ball of data
                    else:
                        # increment this counter meant to limit the number of blocks to a sane amount
                        triggered_blocks += 1

                        # send the block whatever it is
                        yield block

                        # if this is a lover or lover_maybe block, reset the counter, else if it's not lover determine if we should end streaming
                        # also I want to make it easier to trigger when already triggered
                        if block_prob >= triggered_prob * continue_factor:

                            # count it toward the STT gate decision
                            self.utterance_voiced_blocks += 1

                            # reset the counter of consecutive silent blocks, because we got one that was not silent
                            post_silence = int(runtime_settings["wernicke_cobra_post_silence_blocks"])

                        else:

                            # if there have been enough consecutive silent/ignore blocks,
                            # then we're done with transmission, reset everything and throw a None to signal the end
                            if post_silence <= 0 or triggered_blocks > triggered_block_limit:
                                log.wernicke.debug("untriggered")
                                triggered = False
                                yield None
                                ring_buffer.clear()
                                voiced_ring.clear()
                            else:
                                post_silence -= 1

        class AudioWithWebRTC(object):
            """Handles audio input from the microphone and processes it using WebRTC."""

            def __init__(self):

                # start the webrtc vad
                log.wernicke.debug("Initializing webrtcvad...")
                self.vad = webrtcvad.Vad()
                self.vad.set_mode(int(runtime_settings["wernicke_webrtc_mode"]))

                # How many blocks in the utterance currently being collected
                # were called speech by the VAD. Read by the main loop when the
                # collector yields None, and used to decide whether the
                # utterance is worth an STT call. See vad_tuner for why this is
                # gated after collection instead of by raising the trigger
                # threshold.
                self.utterance_voiced_blocks = 0

            def read(self):
                """Return a block of audio data, blocking if necessary."""

                # There's a thread up there constantly popping stuff into this buffer queue
                nonlocal buffer_queue

                # first we get 2 channels from the serial port
                # frame size is 512, width is 16 bit, rate is 16000, channels is 2
                # so each block is 512 * 2 * 2 = 2048 bytes
                # then we split it into two mono channels, and take the second one, because that's her best ear
                # then we add 15 to the volume because the mics are really quiet
                # so this happens 31.25 times per second
                # which also means 0.032 seconds per block
                gain_db = int(runtime_settings["wernicke_mic_gain_db"])
                in_audio = (
                    AudioSegment(
                        data=buffer_queue.get(),
                        sample_width=2,
                        frame_rate=16000,
                        channels=2,
                    ).split_to_mono()[1] + gain_db
                )

                return in_audio.raw_data

            def collector(self):
                """Generator that yields series of consecutive audio blocks comprising each utterence, separated by yielding a single None.
                Example: (block, ..., block, None, block, ..., block, None, ...)
                            |---utterence---|        |---utterence---|
                """
                num_padding_blocks = int(runtime_settings["wernicke_padding_blocks"])
                ring_buffer = deque(maxlen=num_padding_blocks)

                # Parallel ring of the VAD verdict for each padded block, so
                # pre-roll voiced blocks count toward the utterance total too.
                voiced_ring = deque(maxlen=num_padding_blocks)

                # triggered means we're currently seeing blocks that are not silent
                triggered = False

                # Limit the number of blocks accumulated to some sane amount, after I discovered minute-long recordings
                triggered_blocks = 0
                triggered_block_limit = int(runtime_settings["wernicke_triggered_block_limit"])

                # this tracks the probability of speech over the last second
                block_prob = 0.0
                block_prob_window = float(runtime_settings["wernicke_webrtc_prob_window"])
                last_mode = int(runtime_settings["wernicke_webrtc_mode"])

                while True:
                    # forever read new blocks of audio data
                    desired_padding_blocks = int(runtime_settings["wernicke_padding_blocks"])
                    if desired_padding_blocks != ring_buffer.maxlen:
                        ring_buffer = deque(ring_buffer, maxlen=desired_padding_blocks)
                        voiced_ring = deque(voiced_ring, maxlen=desired_padding_blocks)

                    block = self.read()

                    current_mode = int(runtime_settings["wernicke_webrtc_mode"])
                    if current_mode != last_mode:
                        self.vad.set_mode(current_mode)
                        last_mode = current_mode

                    try:

                        # webrtcvad only accepts 10/20/30ms frames. At 16000Hz a
                        # 30ms frame is 16000 * 0.03 = 480 samples = 960 bytes.
                        # A block is 512 samples (1024 bytes), so a single 960
                        # byte frame leaves the last 64 bytes of every block
                        # unexamined. Instead check two 10ms frames (320 bytes
                        # each) plus one 10ms frame from the tail, so the whole
                        # block is covered and a voiced onset sitting in those
                        # last 2ms isn't silently dropped. Any voiced sub-frame
                        # makes the block voiced.
                        is_speech = (
                            self.vad.is_speech(block[0:320], sample_rate=16000)
                            or self.vad.is_speech(block[320:640], sample_rate=16000)
                            or self.vad.is_speech(block[704:1024], sample_rate=16000)
                        )

                    except Exception as ex:
                        log.wernicke.error("WebRTC VAD error: %s", ex)
                        is_speech = False

                    # I want to calculate a running average of the probability of speech over the last second
                    triggered_prob = float(runtime_settings["wernicke_webrtc_trigger_prob"])
                    continue_factor = float(runtime_settings["wernicke_triggered_continue_factor"])
                    triggered_block_limit = int(runtime_settings["wernicke_triggered_block_limit"])
                    block_prob_window = float(runtime_settings["wernicke_webrtc_prob_window"])

                    if is_speech:
                        # if this is speech, then the probability is 1.0
                        block_prob = (block_prob * (block_prob_window - 1) + 1.0) / block_prob_window
                    else:
                        # if this is not speech, then the probability is 0.0
                        block_prob = (block_prob * (block_prob_window - 1)) / block_prob_window

                    # NOT triggered
                    # when not triggered, it means we're not currently collecting audio for processing
                    if not triggered:
                        ring_buffer.append(block)
                        voiced_ring.append(is_speech)
                        if block_prob >= triggered_prob:
                            # whether we're triggered or not, immediately notify that lover is speaking
                            # timing is important
                            # if lover wasn't already speaking, notify they are now
                            hey_honey({"class": "speaking_start"})

                            log.wernicke.debug("triggered")
                            triggered_blocks = 1
                            triggered = True

                            # Voiced blocks sitting in the pre-roll are part of
                            # this utterance, so seed the count from them.
                            self.utterance_voiced_blocks = sum(
                                1 for voiced in voiced_ring if voiced
                            )

                            # if we were just triggered, send all the past audio blocks that were in the queue and empty it
                            for stored_block in ring_buffer:
                                yield stored_block
                            ring_buffer.clear()
                            voiced_ring.clear()

                            # this is to track how many silent/ignore blocks we've had, so we can stop at some point
                            post_silence = int(runtime_settings["wernicke_webrtc_post_silence_blocks"])

                    # TRIGGERED!
                    # when triggered, it means we are currently in the middle of an utterance and accumulating it into a ball of data
                    else:
                        # increment this counter meant to limit the number of blocks to a sane amount
                        triggered_blocks += 1

                        # count it toward the STT gate decision
                        if is_speech:
                            self.utterance_voiced_blocks += 1

                        # send the block whatever it is
                        yield block

                        # if this is a lover or lover_maybe block, reset the counter, else if it's not lover determine if we should end streaming
                        # also I want to make it easier to trigger when already triggered
                        if block_prob >= triggered_prob * continue_factor:

                            # reset the counter of consecutive silent blocks, because we got one that was not silent
                            post_silence = int(runtime_settings["wernicke_webrtc_post_silence_blocks"])

                        else:

                            # if there have been enough consecutive silent/ignore blocks,
                            # then we're done with transmission, reset everything and throw a None to signal the end
                            if post_silence <= 0 or triggered_blocks > triggered_block_limit:
                                log.wernicke.debug("untriggered")
                                triggered = False
                                yield None
                                ring_buffer.clear()
                                voiced_ring.clear()
                            else:
                                post_silence -= 1

        class AudioWithSilero(AudioWithWebRTC):
            """Handles audio input from the microphone and processes it using Silero VAD.

            Silero (https://github.com/snakers4/silero-vad) is a small neural VAD that
            returns a real speech probability for every 32 ms block, so unlike the
            WebRTC collector there is no EMA to build a probability out of binary
            votes. That makes onset detection fast (a few blocks instead of ~0.6 s)
            and lets it reject steady noise (TV hiss, white-noise generator) that
            WebRTC calls speech. read() is inherited: same ear selection and gain.
            """

            def __init__(self):
                from christine.silero_vad import SileroVAD

                log.wernicke.debug("Initializing Silero VAD...")
                self.silero = SileroVAD()
                self.utterance_voiced_blocks = 0

            def _block_probability(self, block):
                """Speech probability for one block, with the VAD-only input gain applied.

                Her mics are very quiet (many real utterances have an RMS under 100 of
                32768) and Silero was trained on much hotter audio, so the VAD sees a
                digitally boosted copy. The audio that goes on to STT is untouched.
                """
                gain = float(runtime_settings["wernicke_silero_input_gain"])
                if gain != 1.0:
                    block = audioop.mul(block, 2, gain)
                return self.silero.process(block)

            def collector(self):
                """Same contract as the other collectors: yields blocks of each
                utterance, with a single None marking the end of one."""
                num_padding_blocks = int(runtime_settings["wernicke_padding_blocks"])
                ring_buffer = deque(maxlen=num_padding_blocks)
                voiced_ring = deque(maxlen=num_padding_blocks)

                # Verdicts for the last few blocks while idle, used for onset detection
                recent_verdicts = deque(maxlen=6)

                triggered = False
                triggered_blocks = 0
                post_silence = 0

                while True:
                    desired_padding_blocks = int(runtime_settings["wernicke_padding_blocks"])
                    if desired_padding_blocks != ring_buffer.maxlen:
                        ring_buffer = deque(ring_buffer, maxlen=desired_padding_blocks)
                        voiced_ring = deque(voiced_ring, maxlen=desired_padding_blocks)

                    block = self.read()

                    try:
                        prob = self._block_probability(block)
                    except Exception as ex:
                        log.wernicke.error("Silero VAD error: %s", ex)
                        prob = 0.0

                    threshold = float(runtime_settings["wernicke_silero_threshold"])
                    # Hysteresis: once an utterance is open, a block only needs to
                    # clear a lower bar to keep it open, so trailing syllables and
                    # soft word endings don't end it early.
                    keep_threshold = max(threshold - 0.15, 0.05)
                    triggered_block_limit = int(runtime_settings["wernicke_triggered_block_limit"])

                    is_speech = prob >= threshold

                    if not triggered:
                        ring_buffer.append(block)
                        voiced_ring.append(is_speech)
                        recent_verdicts.append(is_speech)

                        if sum(recent_verdicts) >= int(runtime_settings["wernicke_silero_start_blocks"]):
                            hey_honey({"class": "speaking_start"})

                            log.wernicke.debug("triggered (silero prob %.2f)", prob)
                            triggered_blocks = 1
                            triggered = True
                            recent_verdicts.clear()

                            self.utterance_voiced_blocks = sum(1 for voiced in voiced_ring if voiced)

                            for stored_block in ring_buffer:
                                yield stored_block
                            ring_buffer.clear()
                            voiced_ring.clear()

                            post_silence = int(runtime_settings["wernicke_silero_post_silence_blocks"])

                    else:
                        triggered_blocks += 1

                        if is_speech:
                            self.utterance_voiced_blocks += 1

                        yield block

                        if prob >= keep_threshold:
                            post_silence = int(runtime_settings["wernicke_silero_post_silence_blocks"])
                        else:
                            if post_silence <= 0 or triggered_blocks > triggered_block_limit:
                                log.wernicke.debug("untriggered")
                                triggered = False
                                yield None
                                ring_buffer.clear()
                                voiced_ring.clear()
                                recent_verdicts.clear()
                                # Fresh recurrent state for the next utterance
                                self.silero.reset()
                            else:
                                post_silence -= 1

        # Start all the VAD detection stuff
        if CONFIG.wernicke_vad == 'pvcobra':
            audio = AudioWithCobraVAD()
        elif CONFIG.wernicke_vad == 'webrtcvad':
            audio = AudioWithWebRTC()
        elif CONFIG.wernicke_vad == 'silero':
            audio = AudioWithSilero()
        else:
            log.main.error("Invalid VAD configuration: %s", CONFIG.wernicke_vad)
            return
        log.wernicke.info("Using VAD: %s", CONFIG.wernicke_vad)

        # Warn loudly if the trigger threshold has been pushed somewhere that
        # clips utterance starts. A threshold above the reachable ceiling makes
        # her seem hard of hearing; this is exactly what the old self-tuner did
        # to itself before it saturated.
        try:
            from christine.vad_tuner import vad_tuner
            vad_tuner.check_trigger_sanity()
        except Exception as ex:
            log.main.warning("VAD trigger sanity check failed: %s", ex)

        # blocks is a collector, iterate over it and out come blocks that were classified as speech
        blocks = audio.collector()

        # Audio blocks are accumulated here
        accumulated_data = bytearray()

        # Gets blocks for...                                     ev..                       er....
        for block in blocks:

            # Graceful shutdown
            if shutdown:
                break

            if block is not None:
                # The block is not None, there's new audio data, so add it on
                accumulated_data.extend(block)

            else:
                # When block is None, that signals the end of audio data. Go ahead and do what we want to do with the complete data

                # STT GATE. Now that the whole utterance is in hand we know how
                # many blocks the VAD actually called voice. A real sentence
                # clears this by a wide margin (2s of speech is ~60 blocks);
                # a door click or a single thump has a handful. Dropping those
                # here costs nothing and saves an STT call.
                #
                # This is deliberately done AFTER collection rather than by
                # raising the trigger threshold, because the threshold is an EMA
                # that needs ~0.6-1.4s of continuous voice to cross and would
                # clip the front of real speech. See vad_tuner's docstring.
                voiced_blocks = int(getattr(audio, 'utterance_voiced_blocks', 0))
                min_voiced = int(runtime_settings.get("wernicke_min_voiced_blocks", 0))

                if min_voiced > 0 and voiced_blocks < min_voiced:
                    log.wernicke.debug(
                        "Utterance gated before STT: %d voiced blocks (%.2fs) < %d minimum",
                        voiced_blocks, voiced_blocks * 0.032, min_voiced
                    )
                    hey_honey({
                        "class": "utterance_gated",
                        "voiced_blocks": voiced_blocks,
                        "min_voiced_blocks": min_voiced,
                    })
                    accumulated_data = bytearray()
                    continue

                # first send a signal over this comms pipe to let the main process know we're about to send some audio data
                hey_honey({"class": "utterance", "voiced_blocks": voiced_blocks})

                # send the audio data back to the main process using a separate pipe that won't be pickling anything
                hey_honey_audio(accumulated_data)

                # reset the accumulated data
                accumulated_data = bytearray()


# Instantiate
wernicke = Wernicke()

# Note: Subprocess will be started in run() method after shared memory injection
