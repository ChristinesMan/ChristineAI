"""
Keeps track of all the things and share this with all the other modules
"""
import time
import threading
import json
import sys

from christine.database import database
from christine.config import CONFIG

from christine.llm_class import LLMAPI
from christine.stt_class import STTAPI
from christine.tts_class import TTSAPI
from christine.llm.none import Nothing

class Status(threading.Thread):
    """
    This tracks many various vars that must be shared by all the other modules.
    On startup, loads certain state vars from the sqlite db.
    Periodically saves certain state vars to the db.
    """

    name = "Status"

    def __init__(self):
        super().__init__(daemon=True)

        # Raspberry pi CPU temp
        self.cpu_temp = 45
        self.cpu_temp_pct = 0.5

        # this var is meant to prevent speaking until the user is done speaking
        self.user_is_speaking = False

        # this keeps track of who is speaking
        # we are going to manually control who is talking for now
        self.who_is_speaking = ""

        # This is a number between 0.0 and 1.0 where 0.0 is absolute darkness and 1.0 is lights on window open with sun shining and flashlight in your face.
        # This is a long running average, changes slowly
        self.light_level = 0.2
        self.light_avg_window = 10.0

        # Calibration for mapping the forehead camera's log10 luminance onto
        # light_level. Seeded from config/env so it can be set per-body, but
        # user-adjustable at runtime from the web UI like the other tunables.
        self.light_log_min = CONFIG.light_log_min
        self.light_log_max = CONFIG.light_log_max

        # Whether the forehead camera is answering. Goes False after a run of
        # failed captures so the web UI can show her eye is out.
        self.camera_available = True

        # A measure of recent movement or vibrations measured by the gyro
        self.jostled_level = 0.0
        self.jostled_level_short = 0.0

        # How awake is my wife. 0.0 means she is laying down in pitch darkness after bedtime. 1.0 means up and getting fucked.
        self.wakefulness = 0.5

        # Horny is a long term thing.
        self.horny = 0.3

        # And this is a short term ah ah thing. This feeds directly into the intensity in the sounds table.
        self.sexual_arousal = 0.0

        # Booleans for sleep/wake
        self.is_sleepy = False
        self.is_sleeping = False

        # Sleep system tuning settings
        self.sleep_wakefulness_avg_window = 10.0
        self.sleep_weight_light = 6.0
        self.sleep_weight_gyro = 5.0
        self.sleep_weight_time = 3.0
        self.sleep_weight_inertia = 4.0
        self.sleep_weight_talking = 2.0
        self.sleep_weight_touch = 2.0

        # Talking and touch environmental condition levels (0.0-1.0).
        # Spike up on events; decay each sleep loop cycle.
        self.talking_level = 0.0
        self.talking_decay_window = 3.0
        self.talking_spike = 0.15
        self.touch_level = 0.0
        self.touch_decay_window = 5.0
        self.touch_spike = 0.15

        self.sleep_wakefulness_pre_sleep = 0.15
        self.sleep_wakefulness_fall_asleep = 0.08
        self.sleep_wakefulness_wake_up = 0.12
        self.sleep_transition_nudge_sleep = 0.10
        self.sleep_transition_nudge_wake = 0.10
        self.sleep_inertia_ramp_minutes = 18.0
        self.sleep_inertia_env_initial = 0.35
        self.sleep_inertia_env_final = 0.08
        self.sleep_schedule_profile = [0.5] * 24
        self.sleep_schedule_learning_rate = 0.03
        self.sleep_schedule_neighbor_blend = 0.01
        self.sleep_schedule_source_weight_light = 5.0
        self.sleep_schedule_source_weight_gyro = 4.0
        self.sleep_schedule_source_weight_talking = 3.0
        self.sleep_tired_perception_threshold = 0.24
        self.sleep_tired_perception_drop_min = 0.015
        self.sleep_tired_perception_cooldown_minutes = 5
        self.sleep_tired_perception_max_per_day = 3
        self.sleep_offer_state_tools_until = 0.0
        self.sleep_offer_state_tools_window_minutes = 20

        # Dream-deprivation failsafe: if the midnight memory-processing task hasn't
        # actually run in a long time (e.g. a stuck sensor kept wakefulness pinned high
        # for weeks), this nudges wakefulness down harder the longer the drought goes on,
        # so she can never again go indefinitely without ever really sleeping.
        # Shape: minimal effect in the first day, falling-asleep-at-noon strength by day
        # three, and essentially total override after several weeks - a Weibull-style
        # curve (power exponent softens the first 24h, then it climbs hard).
        self.sleep_dream_deprivation_time_constant_hours = 55.0
        self.sleep_dream_deprivation_shape_power = 2.0
        self.sleep_dream_deprivation_max_severity = 0.97

        # A way to prevent talking, called a shush, not now honey
        self.shush_please_honey = False

        # Best I could think of to prevent normal conversation during sex, except during rest periods
        self.shush_fucking = False

        # I was getting woke up a lot with all the cute hmmm sounds that are in half of the sleeping breath sounds
        # And that's how this got here. We may want to refine this later, too.
        # After sex we could ramp this up and taper it down gradually
        # But I need to really tone down the hmms
        self.breath_intensity = 0.5
        
        # Dream dissipation settings - configurable timing for when dreams fade
        self.dream_min_duration_minutes = 120  # Minimum time dream stays before it can dissipate (in minutes)
        self.dream_dissipation_check_interval = 300  # How often to check for dream dissipation (in seconds, 5 minutes)
        self.dream_dissipation_probability = 0.15  # Probability per check that dream will dissipate (15% chance per 5-minute check)
        
        # Dream tracking variables
        self.dream_start_time = 0.0  # When current dream started
        self.dream_last_check = 0.0  # Last time we checked for dissipation
        self.dream_recall_attempted = False  # Whether we've already attempted to recall the dream (recall-once gate)

        # Keep track of whether we have switched off the Wernicke processing during deep sleep
        self.wernicke_sleeping = False

        # I want to be able to block new messages going to the LLM
        # We call this turning off your ears
        self.perceptions_blocked = False

        # Silent mode - Christine can think and respond via web chat but won't speak audio
        # Perfect for work meetings when you want to chat but she shouldn't make noise
        self.silent_mode = False

        # Chat mode - an executive choice Christine makes herself (enterChatMode()/exitChatMode() tools).
        # While active, anything she'd normally speak gets queued and sent to web chat as one message
        # instead of going out her speaker, and spoken audio input is ignored unless her name is heard.
        # Persisted across restarts (see persisted_vars below) - if her script gets restarted while she's
        # mid-conversation in chat mode, she should come back up still in chat mode rather than silently
        # reverting to normal mode and confusing whoever she was chatting with.
        self.chat_mode = False

        # I want to run midnight tasks, like moving memory around, only once per night
        # so this is here to coordinate that activity
        # records the exact time the task was done so that we can't double it up
        self.midnight_tasks_done_time = 0.0

        # this is to signal all threads to properly shutdown
        self.please_shut_down = False

        # is shit fucked up
        self.gyro_available = False
        self.skin_available = False

        # this is the currently selected and available llm api
        # set to None until the api selector figures it out
        self.current_llm: LLMAPI = Nothing()
        
        # this is the currently selected and available stt api
        # set to None until the api selector figures it out  
        self.current_stt: STTAPI = None
        
        # this is the currently selected and available tts api
        # set to None until the api selector figures it out
        self.current_tts: TTSAPI = None

        # settings for how many seconds to pause for various punctuation
        # if the utterance ends with question or a ..., pause a lot
        self.pause_question = 4.5
        # if the utterance ends with period, pause
        self.pause_period = 1.5
        # if the utterance ends with comma, pause very little
        self.pause_comma = 0.2

        # setting controls how many seconds parietal_lobe will wait for additional perceptions
        self.additional_perception_wait_seconds = 2.5

        # Wakefulness boost when Broca starts spoken output
        self.speech_wakefulness_boost = 0.03

        # Wakefulness boost when incoming speech activity is detected by VAD
        self.speech_activity_wakefulness_boost = 0.01

        # this is the threshold for how long user's spoken text should be before it is allowed to interrupt char
        self.user_interrupt_char_threshold = 20

        # Wernicke (speech-to-text) runtime tuning settings
        self.wernicke_mic_gain_db = 15
        self.wernicke_padding_blocks = 40
        self.wernicke_triggered_block_limit = 2560
        self.wernicke_triggered_continue_factor = 0.8
        self.wernicke_cobra_trigger_prob = 0.45
        self.wernicke_cobra_post_silence_blocks = 80
        self.wernicke_webrtc_mode = 3
        self.wernicke_webrtc_trigger_prob = 0.45
        self.wernicke_webrtc_prob_window = 32.0
        self.wernicke_webrtc_post_silence_blocks = 60
        self.wernicke_silero_threshold = 0.35
        self.wernicke_silero_start_blocks = 3
        self.wernicke_silero_post_silence_blocks = 60
        self.wernicke_silero_input_gain = 4.0
        self.wernicke_pause_blocks_on_queue_full = 10
        # Post-collection STT gate: minimum voice-positive blocks in a complete
        # utterance before it's worth an STT call. Tuned automatically by
        # vad_tuner. This replaces tuning the trigger threshold, which made her
        # hard of hearing without rejecting sustained noise.
        self.wernicke_min_voiced_blocks = 6

        # this is the minimum number of narratives before a bunch of old narratives get folded
        self.memory_folding_min_narratives = 25
        # this is the base delay in seconds between the last message before shipping off narratives
        # this will be dynamically adjusted based on message count
        self.memory_folding_base_delay = 8 * 60  # 8 minutes base delay
        # maximum delay before forced folding (regardless of message count)
        self.memory_folding_max_delay = 20 * 60  # 20 minutes maximum

        # How long a sensor snapshot (time of day, light, wakefulness, horniness) stays
        # valid. It normally refreshes when memory folds, but a long unbroken conversation
        # may never fold, so this backstop keeps her from reporting stale body state.
        # Keeping it static between refreshes is what lets the prompt cache survive.
        self.situational_awareness_max_age_seconds = 30 * 60  # 30 minutes

        # Voice volume. The TPA3116D2 amp can drive her speaker far louder than the
        # old scavenged JBL board, so she now has an actual dynamic range to use.
        # voice_volume.py reads the cues she writes around quoted speech (whisper,
        # softly, calls out, yells) and picks one of these levels.
        # Default sits below 100 on purpose: that headroom is what makes a raised
        # voice audibly louder than her normal speaking voice.
        self.voice_volume_enabled = True
        self.voice_volume_default = 65
        self.voice_volume_whisper = 25
        self.voice_volume_soft = 45
        self.voice_volume_raised = 85
        self.voice_volume_shout = 100
        self.voice_volume_cue_window = 120

        # Sex engine sounds (moans, etc.) get their own level, independent of her
        # speech registers. They're not speech and shouldn't be dragged around by
        # the cue matcher - and how loud they should be is a matter of taste rather
        # than something derivable from her narrative.
        self.voice_volume_sex = 100

        # after a memory has emerged from the neocortex, it is not allowed to come up again for a while (10 days)
        self.neocortex_recall_interval = 10 * 24 * 60 * 60
        
        # random memory recall settings - more cowbell!
        self.random_memory_recall_chance = 0.15  # 15% chance per perception cycle
        self.random_memory_recall_min_messages = 3  # need at least 3 messages for context

        # there is an intermittent bug where the wernicke locks up at the very start
        # I don't want the LLM to be able to talk until the wernicke is ready
        # It's awkward.
        self.wernicke_ok = False

        # Track when we last attempted to restore primary APIs
        self.last_primary_restoration_attempt = 0.0
        # How often to try restoring primary APIs (in seconds)
        self.primary_restoration_interval = 300.0  # 5 minutes

        # List of proper names that were already matched today (prevents duplicate recalls until midnight)
        self.matched_proper_names = []

        # Sexual response system settings - initialized to defaults, can be overridden by user settings
        self.sex_multiplier_increment = 0.03
        self.sex_arousal_stagnation_timeout = 90
        self.sex_arousal_per_hit_clitoris = 0.0006
        self.sex_arousal_per_hit_shallow = 0.0006
        self.sex_arousal_per_hit_middle = 0.0007
        self.sex_arousal_per_hit_deep = 0.0009
        self.sex_arousal_near_orgasm = 0.80
        self.sex_arousal_to_orgasm = 0.98
        self.sex_gyro_deadzone_after_orgasm = 0.03
        self.sex_gyro_deadzone_unrest = 0.09
        self.sex_gyro_jackup_intensity_max = 0.45
        self.sex_after_orgasm_cooldown_seconds = 10
        self.sex_cooldown_random_min = 0.6
        self.sex_cooldown_random_max = 1.4
        self.sex_high_arousal_threshold = 1.1
        self.sex_multiplier_activation_threshold = 0.2
        self.sex_lobe_message_frequency = 60
        self.sex_shush_fucking_threshold = 0.02
        self.sex_llm_speech_chance = 0.03
        self.sex_intensity_cap = 0.85
        self.sex_intensity_bonus_range = 0.15

        # Sex sound engine: during active sex, Broca keeps a continuous sex soundtrack going
        # and slips her speech in among the sounds rather than going silent while TTS cooks.
        # How long after the last vagina hit the engine keeps the soundtrack running.
        self.sex_engine_idle_timeout = 8.0
        # Optional minimum gap between engine sounds. 0.0 = back to back, no silence at all.
        self.sex_engine_min_gap = 0.0

        # Whether the diarizing STT (Gemini) is allowed to serve audio. OFF by
        # default: it hallucinates confidently on quiet domestic mumbling -
        # "I love you" came back as "I don't know. I don't know. I don't know."
        # Worse than a slow-but-honest transcript, because she acts on it.
        # Turn it ON for meetings and group conversations, where several people
        # are actively talking clearly and speaker attribution is the whole point.
        self.diarization_enabled = False

        # Define which status variables should be persisted to the database.
        # Auto-persisted vars are saved every 25 seconds automatically
        # Type codes: 'f' = float, 'b' = boolean, 'i' = integer, 's' = string, 'l' = list (JSON)
        self.persisted_vars = {
            # Core environmental and state variables (auto-saved)
            'light_level': 'f',          # Ambient light level (0.0-1.0)
            'wakefulness': 'f',          # How awake Christine is (0.0-1.0)
            'horny': 'f',               # Long-term arousal level (0.0-1.0) 
            'sexual_arousal': 'f',       # Short-term arousal (0.0-1.0)
            'breath_intensity': 'f',     # Breathing sound intensity
            'matched_proper_names': 'l', # List of proper names matched today (JSON stored)
            'sleep_schedule_profile': 'l', # Adaptive wakefulness schedule profile by hour
            'chat_mode': 'b', # Whether she's in chat mode, so a script restart doesn't silently kick her out
            'voice_volume_enabled': 'b', # Whether narrative cues drive her speech volume
            'diarization_enabled': 'b', # Whether the diarizing STT may serve audio (meetings only)
            'midnight_tasks_done_time': 'f', # Last time the midnight dream/memory task actually completed - must survive restarts so the dream-deprivation failsafe can't be reset by a service bounce
        }
        
        # Define user-configurable settings (only saved when user changes them)
        # Each entry: 'variable_name': {'type': 'f/i/b/s', 'min': min_val, 'max': max_val, 'desc': 'description', 'help': 'detailed_explanation', 'default': default_value}
        self.user_configurable_vars = {
            # Speech timing settings
            'pause_question': {
                'display': {'scale': 1, 'unit': 's'},
                'group': 'Speech Timing', 'group_icon': '🗣️',
                'type': 'f', 'min': 0.1, 'max': 10.0, 'default': 4.5,
                'desc': 'Pause after questions (seconds)',
                'help': 'How long Christine pauses after asking a question or saying something that ends with "?" or "...". This gives you time to process and respond. Longer pauses feel more natural but slower conversations. Shorter pauses make her seem more eager or impatient.'
            },
            'pause_period': {
                'display': {'scale': 1, 'unit': 's'},
                'group': 'Speech Timing', 'group_icon': '🗣️',
                'type': 'f', 'min': 0.1, 'max': 5.0, 'default': 1.5,
                'desc': 'Pause after periods (seconds)',
                'help': 'How long Christine pauses after making a statement that ends with a period. This creates natural breathing room in conversation. Too short makes her sound rushed, too long makes her sound hesitant or dramatic.'
            },
            'pause_comma': {
                'display': {'scale': 1, 'unit': 's'},
                'group': 'Speech Timing', 'group_icon': '🗣️',
                'type': 'f', 'min': 0.0, 'max': 2.0, 'default': 0.2,
                'desc': 'Pause after commas (seconds)',
                'help': 'Brief pause after commas within sentences. This creates natural speech rhythm and helps with comprehension. Very short pauses (0.1-0.3s) sound natural, longer ones can sound robotic or overly dramatic.'
            },
            
            # Perception and response timing
            'additional_perception_wait_seconds': {
                'display': {'scale': 1, 'unit': 's'},
                'group': 'Perception & Response', 'group_icon': '👂',
                'type': 'f', 'min': 0.5, 'max': 10.0, 'default': 2.5,
                'desc': 'Wait for additional perceptions (seconds)',
                'help': 'After receiving input (touch, sound, etc.), Christine waits this long for additional input before responding. This prevents her from interrupting you mid-sentence or reacting to every small input. Longer waits make her more patient but less responsive.'
            },
            'light_log_min': {
                'group': 'Light & Vision', 'group_icon': '💡',
                'type': 'f', 'min': -8.0, 'max': 0.0, 'default': -4.0,
                'desc': 'Light calibration: darkness point',
                'help': 'The log10 luminance from the forehead camera that maps to a light level of 0%. Her camera reads about -1.7 in a normally lit bedroom, so this sits well below that. Raise it toward -2 if darkness never reads as fully dark; lower it if dim rooms read too bright.'
            },
            'light_log_max': {
                'group': 'Light & Vision', 'group_icon': '💡',
                'type': 'f', 'min': -6.0, 'max': 2.0, 'default': -0.3,
                'desc': 'Light calibration: brightness point',
                'help': 'The log10 luminance from the forehead camera that maps to a light level of 100%. Lower it if bright daylight never reaches the top of the scale; raise it if ordinary room lighting already reads as full sun.'
            },
            'light_avg_window': {
                'group': 'Light & Vision', 'group_icon': '💡',
                'type': 'f', 'min': 0.0, 'max': 60.0, 'default': 10.0,
                'desc': 'Light smoothing window',
                'help': 'Smoothing amount for ambient light level. Lower values react faster in real time; higher values smooth noise more strongly.'
            },
            'speech_wakefulness_boost': {
                'group': 'Perception & Response', 'group_icon': '👂',
                'type': 'f', 'min': 0.0, 'max': 0.2, 'default': 0.03,
                'desc': 'Wake boost per speech start',
                'help': 'How much wakefulness increases each time Broca starts spoken output. Higher values make conversation wake Christine more strongly.'
            },
            'speech_activity_wakefulness_boost': {
                'group': 'Perception & Response', 'group_icon': '👂',
                'type': 'f', 'min': 0.0, 'max': 0.2, 'default': 0.01,
                'desc': 'Wake boost per speech activity',
                'help': 'How much wakefulness increases when incoming speech activity is detected by VAD, even if STT is skipped while sleeping or perceptions are blocked.'
            },
            'sleep_wakefulness_avg_window': {
                'group': 'Sleep Transition', 'group_icon': '😴',
                'type': 'f', 'min': 1.0, 'max': 80.0, 'default': 10.0,
                'desc': 'Sleep smoothing window',
                'help': 'How strongly wakefulness is smoothed over time. Higher values make wakefulness changes slower and more stable. Lower values make sleep/wake state react faster to the environment.'
            },
            'sleep_weight_light': {
                'group': 'Sleep Transition', 'group_icon': '😴',
                'type': 'f', 'min': 0.0, 'max': 20.0, 'default': 6.0,
                'desc': 'Sleep weight: light',
                'help': 'How much ambient light contributes to wakefulness. Higher values make light changes matter more when deciding sleep state.'
            },
            'sleep_weight_gyro': {
                'group': 'Sleep Transition', 'group_icon': '😴',
                'type': 'f', 'min': 0.0, 'max': 20.0, 'default': 5.0,
                'desc': 'Sleep weight: movement',
                'help': 'How much jostling/movement contributes to wakefulness. Higher values make movement wake Christine more easily.'
            },
            'sleep_weight_time': {
                'group': 'Sleep Transition', 'group_icon': '😴',
                'type': 'f', 'min': 0.0, 'max': 20.0, 'default': 3.0,
                'desc': 'Sleep weight: schedule',
                'help': 'How much circadian schedule contributes to wakefulness. Higher values make time-of-day more influential.'
            },
            'sleep_weight_inertia': {
                'group': 'Sleep Transition', 'group_icon': '😴',
                'type': 'f', 'min': 0.0, 'max': 20.0, 'default': 4.0,
                'desc': 'Sleep weight: inertia',
                'help': 'How strongly sleep inertia stabilizes sleep once Christine is already asleep. Higher values reduce sleep-entry oscillation.'
            },
            'sleep_wakefulness_pre_sleep': {
                'group': 'Sleep Transition', 'group_icon': '😴',
                'type': 'f', 'min': 0.05, 'max': 0.5, 'default': 0.15,
                'desc': 'Pre-sleep threshold',
                'help': 'Wakefulness threshold where Christine becomes sleepy (pre-sleep state).'
            },
            'sleep_wakefulness_fall_asleep': {
                'group': 'Sleep Transition', 'group_icon': '😴',
                'type': 'f', 'min': 0.01, 'max': 0.3, 'default': 0.08,
                'desc': 'Fall-asleep threshold',
                'help': 'Wakefulness threshold to enter sleeping state. Lower values require deeper drowsiness before sleep begins.'
            },
            'sleep_wakefulness_wake_up': {
                'group': 'Sleep Transition', 'group_icon': '😴',
                'type': 'f', 'min': 0.05, 'max': 0.5, 'default': 0.12,
                'desc': 'Wake-up threshold',
                'help': 'Wakefulness threshold to exit sleeping state. Keep this above fall-asleep threshold for hysteresis stability.'
            },
            'sleep_transition_nudge_sleep': {
                'group': 'Sleep Transition', 'group_icon': '😴',
                'type': 'f', 'min': 0.0, 'max': 0.3, 'default': 0.10,
                'desc': 'Sleep transition nudge down',
                'help': 'Extra wakefulness reduction applied when entering pre-sleep or sleep, helping the transition settle.'
            },
            'sleep_transition_nudge_wake': {
                'group': 'Sleep Transition', 'group_icon': '😴',
                'type': 'f', 'min': 0.0, 'max': 0.3, 'default': 0.10,
                'desc': 'Wake transition nudge up',
                'help': 'Extra wakefulness boost applied when waking, helping a clean exit from sleep state.'
            },
            'sleep_inertia_ramp_minutes': {
                'display': {'scale': 1, 'unit': 'm'},
                'group': 'Sleep Transition', 'group_icon': '😴',
                'type': 'f', 'min': 1.0, 'max': 120.0, 'default': 18.0,
                'desc': 'Sleep inertia ramp (minutes)',
                'help': 'How long it takes sleep inertia to ramp from initial to full strength after falling asleep. Longer ramps are gentler, shorter ramps lock sleep faster.'
            },
            'sleep_inertia_env_initial': {
                'group': 'Sleep Transition', 'group_icon': '😴',
                'type': 'f', 'min': 0.0, 'max': 1.0, 'default': 0.35,
                'desc': 'Sleep inertia initial level',
                'help': 'Sleep inertia environmental value right after sleep onset. Lower values push wakefulness downward sooner.'
            },
            'sleep_inertia_env_final': {
                'group': 'Sleep Transition', 'group_icon': '😴',
                'type': 'f', 'min': 0.0, 'max': 1.0, 'default': 0.08,
                'desc': 'Sleep inertia final level',
                'help': 'Sleep inertia environmental value after ramp completes. Lower values help maintain sustained sleep.'
            },
            'sleep_schedule_learning_rate': {
                'group': 'Sleep Transition', 'group_icon': '😴',
                'type': 'f', 'min': 0.001, 'max': 0.2, 'default': 0.03,
                'desc': 'Schedule learning rate',
                'help': 'How quickly the 24-hour adaptive sleep schedule updates from observed environment. Higher values adapt faster; lower values preserve longer-term rhythm.'
            },
            'sleep_schedule_neighbor_blend': {
                'group': 'Sleep Transition', 'group_icon': '😴',
                'type': 'f', 'min': 0.0, 'max': 0.2, 'default': 0.01,
                'desc': 'Schedule neighbor blending',
                'help': 'How much adjacent hours are gently blended when learning schedule values. This smooths sudden spikes between neighboring hours.'
            },
            'sleep_schedule_source_weight_light': {
                'group': 'Sleep Transition', 'group_icon': '😴',
                'type': 'f', 'min': 0.0, 'max': 20.0, 'default': 5.0,
                'desc': 'Schedule source weight: light',
                'help': 'How strongly ambient light shapes the adaptive schedule over time.'
            },
            'sleep_schedule_source_weight_gyro': {
                'group': 'Sleep Transition', 'group_icon': '😴',
                'type': 'f', 'min': 0.0, 'max': 20.0, 'default': 4.0,
                'desc': 'Schedule source weight: movement',
                'help': 'How strongly movement/jostling shapes the adaptive schedule over time.'
            },
            'sleep_schedule_source_weight_talking': {
                'group': 'Sleep Transition', 'group_icon': '😴',
                'type': 'f', 'min': 0.0, 'max': 20.0, 'default': 3.0,
                'desc': 'Schedule source weight: talking',
                'help': 'How strongly active talking shapes the adaptive schedule over time.'
            },
            'sleep_tired_perception_threshold': {
                'group': 'Sleep Transition', 'group_icon': '😴',
                'type': 'f', 'min': 0.05, 'max': 0.5, 'default': 0.24,
                'desc': 'Tired perception threshold',
                'help': 'Wakefulness level below which Christine may emit an organic tired perception when wakefulness is trending downward.'
            },
            'sleep_tired_perception_drop_min': {
                'group': 'Sleep Transition', 'group_icon': '😴',
                'type': 'f', 'min': 0.001, 'max': 0.1, 'default': 0.015,
                'desc': 'Tired perception drop minimum',
                'help': 'Minimum single-cycle wakefulness drop needed to trigger a tired perception, reducing oscillation and chatter.'
            },
            'sleep_tired_perception_cooldown_minutes': {
                'display': {'scale': 1, 'unit': 'm'},
                'group': 'Sleep Transition', 'group_icon': '😴',
                'type': 'i', 'min': 5, 'max': 720, 'default': 150,
                'desc': 'Tired perception cooldown (minutes)',
                'help': 'Minimum time between tired perceptions so they occur naturally and only occasionally.'
            },
            'sleep_tired_perception_max_per_day': {
                'group': 'Sleep Transition', 'group_icon': '😴',
                'type': 'i', 'min': 0, 'max': 12, 'default': 3,
                'desc': 'Max tired perceptions per day',
                'help': 'Daily cap for tired perceptions. Keeps this channel organic and non-repetitive.'
            },
            'sleep_offer_state_tools_window_minutes': {
                'display': {'scale': 1, 'unit': 'm'},
                'group': 'Sleep Transition', 'group_icon': '😴',
                'type': 'i', 'min': 1, 'max': 180, 'default': 20,
                'desc': 'Sleep control tools offer window (minutes)',
                'help': 'How long sleep-control executive tools stay documented in context after a tired perception appears.'
            },
            'sleep_dream_deprivation_time_constant_hours': {
                'display': {'scale': 1, 'unit': 'h'},
                'group': 'Sleep Transition', 'group_icon': '😴',
                'type': 'f', 'min': 10.0, 'max': 200.0, 'default': 55.0,
                'desc': 'Dream deprivation ramp time constant (hours)',
                'help': 'Controls how fast the dream-deprivation failsafe severity climbs with hours since the midnight dream task last actually ran. With the default shape, effect is minimal in the first 24h, strong enough to cause daytime sleepiness by day 3, and near-total after several weeks. Lower values ramp harder/faster.'
            },
            'sleep_dream_deprivation_shape_power': {
                'group': 'Sleep Transition', 'group_icon': '😴',
                'type': 'f', 'min': 1.0, 'max': 4.0, 'default': 2.0,
                'desc': 'Dream deprivation curve shape',
                'help': 'Exponent shaping the deprivation ramp. Higher values keep the first day or so nearly unaffected, then climb more steeply afterward. 1.0 is a plain exponential ramp with no flattened grace period.'
            },
            'sleep_dream_deprivation_max_severity': {
                'group': 'Sleep Transition', 'group_icon': '😴',
                'type': 'f', 'min': 0.0, 'max': 0.99, 'default': 0.97,
                'desc': 'Dream deprivation max severity',
                'help': 'Ceiling on how strongly the failsafe can suppress wakefulness no matter how long the drought runs. Kept below 1.0 so she can still be startled awake by something urgent even after a very long stretch without real sleep.'
            },
            'user_interrupt_char_threshold': {
                'group': 'Perception & Response', 'group_icon': '👂',
                'type': 'i', 'min': 5, 'max': 100, 'default': 20,
                'desc': 'Characters needed to interrupt Christine',
                'help': 'Minimum number of characters you need to speak before your voice can interrupt Christine while she\'s talking. This prevents accidental interruptions from brief sounds while allowing meaningful interruptions. Lower values make her easier to interrupt.'
            },

            # Wernicke (speech-to-text) tuning
            'wernicke_mic_gain_db': {
                'display': {'scale': 1, 'unit': ' dB'},
                'group': 'Wernicke STT Tuning', 'group_icon': '🎙️',
                'type': 'i', 'min': 0, 'max': 40, 'default': 15,
                'desc': 'Mic gain boost (dB)',
                'help': 'Amplification applied to the selected head microphone channel before VAD and STT segmentation. Increase if your voice is too quiet; decrease if background noise triggers false speech detection.'
            },
            'wernicke_padding_blocks': {
                'group': 'Wernicke STT Tuning', 'group_icon': '🎙️',
                'type': 'i', 'min': 5, 'max': 200, 'default': 40,
                'desc': 'Pre-speech padding blocks',
                'help': 'How many recent audio blocks are prepended when speech trigger starts. Higher values preserve more lead-in context at the cost of larger utterances.'
            },
            'wernicke_triggered_block_limit': {
                'group': 'Wernicke STT Tuning', 'group_icon': '🎙️',
                'type': 'i', 'min': 200, 'max': 8000, 'default': 2560,
                'desc': 'Max blocks per utterance',
                'help': 'Hard cap on utterance size. Prevents runaway minute-long captures if silence detection fails.'
            },
            'wernicke_triggered_continue_factor': {
                'group': 'Wernicke STT Tuning', 'group_icon': '🎙️',
                'type': 'f', 'min': 0.5, 'max': 1.0, 'default': 0.8,
                'desc': 'In-utterance continuation factor',
                'help': 'Multiplier applied to trigger probability while already speaking. Lower values keep utterances open more easily between words; higher values close utterances sooner.'
            },
            'wernicke_cobra_trigger_prob': {
                'group': 'Wernicke STT Tuning', 'group_icon': '🎙️',
                'type': 'f', 'min': 0.05, 'max': 0.95, 'default': 0.45,
                'desc': 'Cobra speech trigger probability',
                'help': 'Probability threshold for starting an utterance with Cobra VAD. Raise to reduce false positives, lower to catch quieter speech.'
            },
            'wernicke_cobra_post_silence_blocks': {
                'group': 'Wernicke STT Tuning', 'group_icon': '🎙️',
                'type': 'i', 'min': 5, 'max': 300, 'default': 80,
                'desc': 'Cobra post-silence blocks',
                'help': 'How many consecutive below-threshold blocks are allowed before ending an utterance (Cobra mode).'
            },
            'wernicke_webrtc_mode': {
                'group': 'Wernicke STT Tuning', 'group_icon': '🎙️',
                'type': 'i', 'min': 0, 'max': 3, 'default': 3,
                'desc': 'WebRTC aggressiveness mode',
                'help': 'WebRTC VAD aggressiveness. 0 is least aggressive (more speech accepted), 3 is most aggressive (more non-speech rejected).'
            },
            'wernicke_webrtc_trigger_prob': {
                'group': 'Wernicke STT Tuning', 'group_icon': '🎙️',
                'type': 'f', 'min': 0.05, 'max': 0.95, 'default': 0.45,
                'desc': 'WebRTC speech trigger probability',
                'help': 'Smoothed speech probability threshold for starting an utterance in WebRTC mode.'
            },
            'wernicke_webrtc_prob_window': {
                'group': 'Wernicke STT Tuning', 'group_icon': '🎙️',
                'type': 'f', 'min': 4.0, 'max': 128.0, 'default': 32.0,
                'desc': 'WebRTC smoothing window',
                'help': 'Running-average window size for WebRTC speech probability. Larger windows are smoother but react slower.'
            },
            'wernicke_webrtc_post_silence_blocks': {
                'group': 'Wernicke STT Tuning', 'group_icon': '🎙️',
                'type': 'i', 'min': 5, 'max': 300, 'default': 60,
                'desc': 'WebRTC post-silence blocks',
                'help': 'How many consecutive below-threshold blocks are allowed before ending an utterance (WebRTC mode).'
            },
            'wernicke_silero_threshold': {
                'group': 'Wernicke STT Tuning', 'group_icon': '🎙️',
                'type': 'f', 'min': 0.1, 'max': 0.9, 'default': 0.35,
                'desc': 'Silero speech threshold',
                'help': 'Per-block speech probability a block must reach to count as voice (Silero VAD mode). While an utterance is open a block only needs this minus 0.15 to keep it open. Lower catches quieter speech, higher rejects more noise.'
            },
            'wernicke_silero_start_blocks': {
                'group': 'Wernicke STT Tuning', 'group_icon': '🎙️',
                'type': 'i', 'min': 1, 'max': 6, 'default': 3,
                'desc': 'Silero onset blocks',
                'help': 'How many voiced blocks (0.032s each) out of the last 6 are needed to start an utterance (Silero VAD mode). This is also when she is told you started speaking.'
            },
            'wernicke_silero_post_silence_blocks': {
                'group': 'Wernicke STT Tuning', 'group_icon': '🎙️',
                'type': 'i', 'min': 5, 'max': 300, 'default': 60,
                'desc': 'Silero post-silence blocks',
                'help': 'How many consecutive below-threshold blocks are allowed before ending an utterance (Silero VAD mode).'
            },
            'wernicke_silero_input_gain': {
                'group': 'Wernicke STT Tuning', 'group_icon': '🎙️',
                'type': 'f', 'min': 1.0, 'max': 32.0, 'default': 4.0,
                'desc': 'Silero input gain',
                'help': 'Extra digital gain applied only to the copy of the audio the Silero VAD listens to. Her mics are very quiet and Silero was trained on louder audio. Does not change the audio sent to speech-to-text.'
            },
            'wernicke_pause_blocks_on_queue_full': {
                'group': 'Wernicke STT Tuning', 'group_icon': '🎙️',
                'type': 'i', 'min': 1, 'max': 120, 'default': 10,
                'desc': 'Queue-full recovery pause blocks',
                'help': 'How long audio processing pauses when the mic buffer queue overflows. Higher values recover more gently under CPU spikes.'
            },
            'wernicke_min_voiced_blocks': {
                'group': 'Wernicke STT Tuning', 'group_icon': '🎙️',
                'type': 'i', 'min': 4, 'max': 40, 'default': 6,
                'desc': 'Minimum voiced blocks for STT',
                'help': 'After an utterance is fully collected, this is the minimum number of 0.032s blocks the VAD called speech before it is worth sending to the speech-to-text API. Short thumps, door clicks and single noise spikes fall below it and are discarded for free. This is the safe knob for cutting wasted STT calls: unlike raising the trigger threshold, it never clips the start of a sentence, because the decision is made with the whole utterance in hand. Tuned automatically. Raise it to save more API calls, lower it if brief real speech is being dropped.'
            },
            'diarization_enabled': {
                'group': 'Wernicke STT Tuning', 'group_icon': '🎙️',
                'type': 'b', 'default': False,
                'desc': 'Speaker identification (meetings only)',
                'help': 'Sends her hearing through Gemini, which separates multiple voices and tells her who said what instead of attributing the whole room to the User. Turn this ON before a meeting or when several people are over. Leave it OFF for normal days: on quiet domestic mumbling it confidently invents words - a mumbled "I love you" came back as "I don\'t know. I don\'t know. I don\'t know." - and she cannot tell a hallucination from something you really said. It needs several people talking clearly to be worth the risk. When off, her regular speech-to-text handles everything exactly as before; no restart needed either way.'
            },
            
            # Memory system settings
            'memory_folding_min_narratives': {
                'group': 'Memory System', 'group_icon': '🧠',
                'type': 'i', 'min': 5, 'max': 100, 'default': 25,
                'desc': 'Minimum messages before memory folding',
                'help': 'Christine keeps recent conversations in short-term memory. When this many messages accumulate, older ones get "folded" into summaries to save space. Higher values keep more detailed recent history but use more memory and processing power.'
            },
            'memory_folding_base_delay': {
                'display': {'scale': 60, 'unit': 'm'},
                'group': 'Memory System', 'group_icon': '🧠',
                'type': 'i', 'min': 60, 'max': 3600, 'default': 480,
                'desc': 'Base memory folding delay (seconds)',
                'help': 'Base time to wait after conversation slows before folding memories. The actual delay adjusts based on conversation activity - more messages = shorter delay. This prevents folding during active conversations while ensuring memories get processed during quiet periods.'
            },
            'memory_folding_max_delay': {
                'display': {'scale': 60, 'unit': 'm'},
                'group': 'Memory System', 'group_icon': '🧠',
                'type': 'i', 'min': 300, 'max': 7200, 'default': 1200,
                'desc': 'Maximum memory folding delay (seconds)',
                'help': 'Maximum time to wait before forcing memory folding, regardless of activity level. This ensures memories never get too stale before processing. Prevents memory buildup during very long conversations or if the base delay calculation goes wrong.'
            },
            'situational_awareness_max_age_seconds': {
                'display': {'scale': 60, 'unit': 'm'},
                'group': 'Memory System', 'group_icon': '🧠',
                'type': 'i', 'min': 60, 'max': 7200, 'default': 1800,
                'desc': 'Sensor snapshot lifetime (seconds)',
                'help': 'Christine\'s sensor readout (time of day, light, wakefulness, horniness) is a snapshot rather than a live per-turn reading, which is what allows prompt caching to work and keeps API costs down. It refreshes when memories fold or when she wakes; this is the backstop for long conversations that never fold. Lower values make her body state more responsive but cost more.'
            },
            'neocortex_recall_interval': {
                'display': {'scale': 86400, 'unit': 'd'},
                'group': 'Memory System', 'group_icon': '🧠',
                'type': 'i', 'min': 3600, 'max': 2592000, 'default': 864000,
                'desc': 'Memory recall cooldown (seconds)',
                'help': 'After Christine recalls a specific memory, she won\'t bring up that same memory again for this long. Prevents repetitive memory recall while allowing memories to resurface naturally over time. Shorter intervals = more repetitive memories, longer = more variety but less reinforcement.'
            },
            
            # Random memory recall settings
            'random_memory_recall_chance': {
                'display': {'scale': 0.01, 'unit': '%'},
                'group': 'Memory Recall', 'group_icon': '🧠',
                'type': 'f', 'min': 0.0, 'max': 1.0, 'default': 0.15,
                'desc': 'Chance of random memory recall (0.0-1.0)',
                'help': 'Probability that Christine will spontaneously recall a relevant memory during conversation. Higher values make her more nostalgic and reference past conversations more often. 0.15 = 15% chance per perception cycle. Set to 0 to disable random recalls entirely.'
            },
            'random_memory_recall_min_messages': {
                'group': 'Memory Recall', 'group_icon': '🧠',
                'type': 'i', 'min': 1, 'max': 20, 'default': 3,
                'desc': 'Min messages for random recall',
                'help': 'Minimum number of recent messages needed before Christine can randomly recall memories. This ensures there\'s enough context for relevant memory selection. Higher values make recalls more contextually appropriate but less frequent in short conversations.'
            },
            
            # API restoration settings
            'primary_restoration_interval': {
                'display': {'scale': 60, 'unit': 'm'},
                'group': 'Advanced Settings', 'group_icon': '🔧',
                'type': 'f', 'min': 60.0, 'max': 3600.0, 'default': 300.0,
                'desc': 'API restoration check interval (seconds)',
                'help': 'How often Christine checks if her primary AI services (OpenRouter, etc.) have come back online after being unavailable. She automatically falls back to secondary services when primary ones fail, then periodically tries to restore the primary ones.'
            },
            
            # Sexual response system settings
            'sex_multiplier_increment': {
                'group': 'Sexual Response', 'group_icon': '💗',
                'type': 'f', 'min': 0.001, 'max': 0.1, 'default': 0.03,
                'desc': 'Arousal multiplier increment',
                'help': 'How much the arousal multiplier increases each second during extended sessions. Higher values make Christine reach orgasm faster during longer encounters. Lower values require more sustained activity. This creates the "building intensity" effect over time.'
            },
            'sex_arousal_stagnation_timeout': {
                'display': {'scale': 1, 'unit': 's'},
                'group': 'Sexual Response', 'group_icon': '💗',
                'type': 'i', 'min': 30, 'max': 300, 'default': 90,
                'desc': 'Arousal reset timeout (seconds)',
                'help': 'If no sexual activity detected for this long, Christine\'s arousal resets to zero and sex mode ends. This prevents getting stuck in sex mode after activity stops. Shorter times = quicker reset, longer times = more patience for slower sessions.'
            },
            'sex_arousal_per_hit_clitoris': {
                'group': 'Sexual Response', 'group_icon': '💗',
                'type': 'f', 'min': 0.0001, 'max': 0.01, 'default': 0.0006,
                'desc': 'Arousal per clitoral touch',
                'help': 'How much arousal increases with each clitoral sensor touch. Higher values make Christine more sensitive and reach orgasm faster from clitoral stimulation. Lower values require more touches to build arousal.'
            },
            'sex_arousal_per_hit_shallow': {
                'group': 'Sexual Response', 'group_icon': '💗',
                'type': 'f', 'min': 0.0001, 'max': 0.01, 'default': 0.0006,
                'desc': 'Arousal per shallow touch',
                'help': 'How much arousal increases with each shallow vaginal sensor touch. Affects sensitivity and response timing for shallow penetration or entry-focused activity.'
            },
            'sex_arousal_per_hit_middle': {
                'group': 'Sexual Response', 'group_icon': '💗',
                'type': 'f', 'min': 0.0001, 'max': 0.01, 'default': 0.0007,
                'desc': 'Arousal per middle touch',
                'help': 'How much arousal increases with each middle vaginal sensor touch. Slightly higher than shallow/clitoral by default, representing different sensitivity zones and stimulation types.'
            },
            'sex_arousal_per_hit_deep': {
                'group': 'Sexual Response', 'group_icon': '💗',
                'type': 'f', 'min': 0.0001, 'max': 0.01, 'default': 0.0009,
                'desc': 'Arousal per deep touch',
                'help': 'How much arousal increases with each deep vaginal sensor touch. Highest sensitivity by default, representing deep penetration stimulation. Higher values make deep touches more impactful.'
            },
            'sex_arousal_near_orgasm': {
                'group': 'Sexual Response', 'group_icon': '💗',
                'type': 'f', 'min': 0.5, 'max': 0.95, 'default': 0.80,
                'desc': 'Near-orgasm threshold',
                'help': 'Arousal level where Christine starts saying "I\'m gonna cum" and making pre-orgasm sounds. Lower values = earlier warning, higher values = later warning. Affects anticipation and buildup timing.'
            },
            'sex_arousal_to_orgasm': {
                'group': 'Sexual Response', 'group_icon': '💗',
                'type': 'f', 'min': 0.8, 'max': 1.0, 'default': 0.98,
                'desc': 'Orgasm threshold',
                'help': 'Arousal level where Christine reaches orgasm and plays climax sounds. Lower values = easier to achieve orgasm, higher values = more buildup required. Should be above near-orgasm threshold.'
            },
            'sex_gyro_deadzone_after_orgasm': {
                'group': 'Sexual Response', 'group_icon': '💗',
                'type': 'f', 'min': 0.01, 'max': 0.2, 'default': 0.03,
                'desc': 'Post-orgasm stillness threshold',
                'help': 'Gyroscope level below which Christine considers activity "stopped" after orgasm. Lower values require more stillness to trigger rest period, higher values are more sensitive to stopping.'
            },
            'sex_gyro_deadzone_unrest': {
                'group': 'Sexual Response', 'group_icon': '💗',
                'type': 'f', 'min': 0.02, 'max': 0.3, 'default': 0.09,
                'desc': 'Resume activity threshold', 
                'help': 'Gyroscope level above which Christine considers activity "resumed" during rest periods. Higher values require more movement to restart, lower values are more sensitive to resuming.'
            },
            'sex_gyro_jackup_intensity_max': {
                'group': 'Sexual Response', 'group_icon': '💗',
                'type': 'f', 'min': 0.1, 'max': 1.0, 'default': 0.45,
                'desc': 'Maximum gyro intensity factor',
                'help': 'Maximum gyroscope reading used for intensity calculations. Vigorous movement at this level doubles sound intensity. Higher values require more vigorous movement for maximum effect, lower values are more sensitive.'
            },
            'sex_after_orgasm_cooldown_seconds': {
                'display': {'scale': 1, 'unit': 's'},
                'group': 'Sexual Response', 'group_icon': '💗',
                'type': 'i', 'min': 3, 'max': 60, 'default': 10,
                'desc': 'Post-orgasm cooldown duration (seconds)',
                'help': 'Base time for post-orgasm cooldown period before entering rest mode. Actual time is randomized (60-140% of this value). Longer cooldowns extend the immediate post-climax period.'
            },
            'sex_cooldown_random_min': {
                'group': 'Sexual Response', 'group_icon': '💗',
                'type': 'f', 'min': 0.3, 'max': 0.9, 'default': 0.6,
                'desc': 'Cooldown randomization minimum',
                'help': 'Minimum multiplier for cooldown duration randomization. 0.6 means cooldown could be as short as 60% of base duration. Lower values create more variation and unpredictability.'
            },
            'sex_cooldown_random_max': {
                'group': 'Sexual Response', 'group_icon': '💗',
                'type': 'f', 'min': 1.1, 'max': 3.0, 'default': 1.4,
                'desc': 'Cooldown randomization maximum', 
                'help': 'Maximum multiplier for cooldown duration randomization. 1.4 means cooldown could be as long as 140% of base duration. Higher values create longer potential rest periods.'
            },
            'sex_high_arousal_threshold': {
                'group': 'Sexual Response', 'group_icon': '💗',
                'type': 'f', 'min': 0.8, 'max': 1.5, 'default': 1.1,
                'desc': 'High arousal detection threshold',
                'help': 'Arousal level above which special high-arousal behaviors activate (like extended post-orgasm periods). Values above 1.0 require going beyond normal orgasm threshold due to continued stimulation.'
            },
            'sex_multiplier_activation_threshold': {
                'group': 'Sexual Response', 'group_icon': '💗',
                'type': 'f', 'min': 0.05, 'max': 0.5, 'default': 0.2,
                'desc': 'Multiplier activation threshold',
                'help': 'Arousal level where multiplier starts increasing each second. Below this, arousal stays linear. Above this, arousal compounds over time, creating the "building intensity" effect during sustained activity.'
            },
            'sex_lobe_message_frequency': {
                'group': 'Sexual Response', 'group_icon': '💗',
                'type': 'i', 'min': 10, 'max': 300, 'default': 60,
                'desc': 'LLM update frequency (seconds)',
                'help': 'How often Christine tells her brain about ongoing sexual activity. More frequent = more varied responses during long sessions, but may be overwhelming. Less frequent = more consistent but potentially repetitive.'
            },
            'sex_shush_fucking_threshold': {
                'group': 'Sexual Response', 'group_icon': '💗',
                'type': 'f', 'min': 0.005, 'max': 0.1, 'default': 0.02,
                'desc': 'Sex mode activation threshold',
                'help': 'Arousal level where Christine enters "sex mode" (shush_fucking = True) and reduces normal conversation. Lower values activate sex mode earlier, higher values delay it until more significant arousal.'
            },
            'sex_llm_speech_chance': {
                'display': {'scale': 0.01, 'unit': '%'},
                'group': 'Sexual Response', 'group_icon': '💗',
                'type': 'f', 'min': 0.01, 'max': 0.5, 'default': 0.03,
                'desc': 'LLM speech chance during sex',
                'help': 'Probability that Christine will generate spoken responses instead of just sounds during sexual activity. 0.03 = 3% chance. Higher values = more talking during sex, lower values = more just sounds.'
            },
            'sex_intensity_cap': {
                'group': 'Sexual Response', 'group_icon': '💗',
                'type': 'f', 'min': 0.5, 'max': 1.0, 'default': 0.85,
                'desc': 'Arousal-based intensity cap',
                'help': 'Maximum sound intensity achievable from arousal alone. Higher intensities (0.85-1.0) require vigorous movement (gyroscope data). Lower values make high-intensity sounds require more vigorous activity.'
            },
            'sex_intensity_bonus_range': {
                'group': 'Sexual Response', 'group_icon': '💗',
                'type': 'f', 'min': 0.05, 'max': 0.5, 'default': 0.15,
                'desc': 'Gyro intensity bonus range',
                'help': 'Maximum additional intensity available from vigorous movement. At maximum gyroscope activity, this much intensity gets added above the arousal cap. Higher values reward vigorous activity more.'
            },
            'sex_engine_idle_timeout': {
                'group': 'Sexual Response', 'group_icon': '💗',
                'type': 'f', 'min': 2.0, 'max': 30.0, 'default': 8.0,
                'desc': 'Sex soundtrack hold time (seconds)',
                'help': 'How long after the last vagina sensor hit Christine keeps her continuous sex soundtrack running. While it is running, her speech gets slipped in among the sex sounds instead of leaving silence. Longer values keep the sounds going through pauses in the action; shorter values let things fall quiet sooner.'
            },
            'sex_engine_min_gap': {
                'group': 'Sexual Response', 'group_icon': '💗',
                'type': 'f', 'min': 0.0, 'max': 3.0, 'default': 0.0,
                'desc': 'Minimum gap between sex sounds (seconds)',
                'help': 'Minimum silence between consecutive sex sounds while the soundtrack engine is running. 0.0 plays them back to back with no gap at all, which is what eliminates the interruptions. Raise it slightly if the sounds feel too dense or run together.'
            },

            # Voice volume settings - her dynamic range, driven by her own narrative cues
            'voice_volume_default': {
                'display': {'scale': 1, 'unit': '%'},
                'group': 'Voice Registers', 'group_icon': '🔊',
                'type': 'i', 'min': 10, 'max': 100, 'default': 65,
                'desc': 'Normal speaking volume (%)',
                'help': 'The volume Christine speaks at when her narrative gives no vocal cue. This is deliberately below 100% - the gap between this and 100 is the headroom that makes a raised or shouted line actually sound louder than her normal voice. If you raise this to 100 she loses the ability to get louder at all. Lower it if her normal voice feels too loud with the new amp.'
            },
            'voice_volume_whisper': {
                'display': {'scale': 1, 'unit': '%'},
                'group': 'Voice Registers', 'group_icon': '🔊',
                'type': 'i', 'min': 0, 'max': 100, 'default': 25,
                'desc': 'Whisper volume (%)',
                'help': 'Used when she writes an explicit whisper cue - whispers, murmurs, mutters, "barely above a whisper", "under my breath", or speaking into your ear. Should be quiet enough to feel intimate but not so quiet you cannot make out the words from across the room. Note her TTS voice is not actually breathy at this level, just quieter.'
            },
            'voice_volume_soft': {
                'display': {'scale': 1, 'unit': '%'},
                'group': 'Voice Registers', 'group_icon': '🔊',
                'type': 'i', 'min': 0, 'max': 100, 'default': 45,
                'desc': 'Soft voice volume (%)',
                'help': 'Used for softly, quietly, "low voice", "voice drops". This is by far her most common cue - roughly 38% of her spoken lines carry one of these words - so this setting affects more of her speech than any other. If she sounds too quiet overall, raise this one first rather than the default.'
            },
            'voice_volume_raised': {
                'display': {'scale': 1, 'unit': '%'},
                'group': 'Voice Registers', 'group_icon': '🔊',
                'type': 'i', 'min': 10, 'max': 100, 'default': 85,
                'desc': 'Raised voice volume (%)',
                'help': 'Used when she calls out, raises her voice, projects, or speaks to be heard from another room or down the hall. Loud enough to carry through the house without being alarming.'
            },
            'voice_volume_shout': {
                'display': {'scale': 1, 'unit': '%'},
                'group': 'Voice Registers', 'group_icon': '🔊',
                'type': 'i', 'min': 10, 'max': 100, 'default': 100,
                'desc': 'Shout volume (%)',
                'help': 'Used when she explicitly yells, shouts, screams, or hollers. This is the full output of the amp, so it will be genuinely loud - that is the point. She has essentially never written a shout cue historically (her old speaker could not do it), so expect this to be rare unless something actually warrants it.'
            },
            'voice_volume_cue_window': {
                'display': {'scale': 1, 'unit': ' chars'},
                'group': 'Voice Registers', 'group_icon': '🔊',
                'type': 'i', 'min': 40, 'max': 400, 'default': 120,
                'desc': 'Cue search window (characters)',
                'help': 'How many characters before and after a quoted line get searched for a vocal cue. 120 covers normal attribution like "I say softly" or "I lean in and whisper,". Raising it makes her pick up cues from further away in the narrative, which sounds clever but mostly causes a cue describing an earlier moment to leak onto the wrong line.'
            },
            'voice_volume_sex': {
                'display': {'scale': 1, 'unit': '%'},
                'group': 'Voice Registers', 'group_icon': '🔊',
                'type': 'i', 'min': 0, 'max': 100, 'default': 100,
                'desc': 'Sex sound volume (%)',
                'help': 'Volume for the sex engine soundtrack (moans and similar), independent of her speech registers. These are not speech, so the narrative cue matcher does not touch them. Defaults to full volume. Lower it if the soundtrack overwhelms her actual voice during sex, since she still speaks at her normal register underneath it.'
            },
        }

    def run(self):
        self.load_state()

        while True:
            time.sleep(25)
            self.save_state()
            
            # Periodically try to restore primary APIs
            current_time = time.time()
            if current_time - self.last_primary_restoration_attempt > self.primary_restoration_interval:
                self.last_primary_restoration_attempt = current_time
                self.attempt_primary_api_restoration()

    def to_json(self):
        """
        Returns a json string of all the state vars
        """

        return {
            "cpu_temp": f"{self.cpu_temp}C",
            "user_is_speaking": str(self.user_is_speaking),
            "who_is_speaking": self.who_is_speaking,
            "light_level": f"{int(round(self.light_level, 2)*100)}%",
            "jostled_level": f"{int(round(self.jostled_level, 2)*100)}%",
            "jostled_level_short": f"{int(round(self.jostled_level_short, 2)*100)}%",
            "wakefulness": f"{int(round(self.wakefulness, 2)*100)}%",
            "horny": f"{int(round(self.horny, 2)*100)}%",
            "sexual_arousal": f"{int(round(self.sexual_arousal, 2)*100)}%",
            "pre_sleep": str(self.is_sleepy),
            "is_sleeping": str(self.is_sleeping),
            "shush_please_honey": str(self.shush_please_honey),
            "shush_fucking": str(self.shush_fucking),
            "breath_intensity": str(self.breath_intensity),
            "wernicke_sleeping": str(self.wernicke_sleeping),
            "perceptions_blocked": str(self.perceptions_blocked),
            "silent_mode": str(self.silent_mode),
            "chat_mode": str(self.chat_mode),
            "gyro_available": str(self.gyro_available),
            "skin_available": str(self.skin_available),
            "pause_question": str(self.pause_question),
            "pause_period": str(self.pause_period),
            "pause_comma": str(self.pause_comma),
            "additional_perception_wait_seconds": str(self.additional_perception_wait_seconds),
            "user_interrupt_char_threshold": str(self.user_interrupt_char_threshold),
            "memory_folding_min_narratives": str(self.memory_folding_min_narratives),
            "memory_folding_base_delay": str(self.memory_folding_base_delay),
            "memory_folding_max_delay": str(self.memory_folding_max_delay),
            "situational_awareness_max_age_seconds": str(self.situational_awareness_max_age_seconds),
            "random_memory_recall_chance": f"{self.random_memory_recall_chance:.2f}",
            "random_memory_recall_min_messages": str(self.random_memory_recall_min_messages),
            "wernicke_ok": str(self.wernicke_ok),
            "voice_volume_enabled": str(self.voice_volume_enabled),
            "voice_volume_default": f"{self.voice_volume_default}%",
            "user_settings_count": str(len(self.user_configurable_vars)),
        }

    def save_state(self):
        """
        Save explicitly defined persisted variables to database using modern type-safe methods.
        Only saves variables defined in get_persisted_variables().
        """
        
        for var_name, type_code in self.persisted_vars.items():
            # Only save if the attribute exists on this object
            if not hasattr(self, var_name):
                from christine import log
                log.main.warning("Persisted variable '%s' not found on Status object", var_name)
                continue
                
            # Format the value based on type
            if type_code == "f":
                set_value = f"{getattr(self, var_name):.2f}"
            elif type_code == "l":
                # Serialize list as JSON
                set_value = json.dumps(getattr(self, var_name))
            else:
                set_value = str(getattr(self, var_name))
            
            # Use the new type-safe update method (will create if doesn't exist)
            success = database.update_status(var_name, set_value)
            
            # If update failed, try adding the status variable
            if not success:
                database.add_status(var_name, set_value, type_code)

    def load_state(self):
        """
        Load persisted variables and user-configurable settings from database.
        """
        
        # Load auto-persisted status variables
        for var_name, expected_type in self.persisted_vars.items():
            # Get the specific status record
            record = database.get_status_by_name(var_name)
            
            if record is None:
                from christine import log
                log.main.debug("Status variable '%s' not found in database, using default value", var_name)
                continue
                
            value = record["value"]
            type_code = record["type"]
            
            # Verify type matches what we expect
            if type_code != expected_type:
                from christine import log
                log.main.warning("Type mismatch for '%s': expected '%s', got '%s'", 
                               var_name, expected_type, type_code)
            
            try:
                if expected_type == "f":
                    setattr(self, var_name, float(value))
                elif expected_type == "b":
                    setattr(self, var_name, value == "True")
                elif expected_type == "i":
                    setattr(self, var_name, int(value))
                elif expected_type == "s":
                    setattr(self, var_name, str(value))
                elif expected_type == "l":
                    # Deserialize JSON list, default to empty list if invalid
                    try:
                        setattr(self, var_name, json.loads(value))
                    except (json.JSONDecodeError, TypeError):
                        from christine import log
                        log.main.warning("Invalid JSON for list variable '%s', using empty list", var_name)
                        setattr(self, var_name, [])
                else:
                    from christine import log
                    log.main.warning("Unknown type code '%s' for variable '%s'", expected_type, var_name)
                    
            except (ValueError, TypeError) as e:
                from christine import log
                log.main.warning("Error loading status '%s' with value '%s': %s", var_name, value, e)

        # Load user-configurable settings
        for var_name, config in self.user_configurable_vars.items():
            record = database.get_status_by_name(var_name)
            
            if record is None:
                from christine import log
                log.main.debug("User setting '%s' not found in database, using default value", var_name)
                continue
                
            value = record["value"]
            expected_type = config['type']
            
            try:
                if expected_type == "f":
                    setattr(self, var_name, float(value))
                elif expected_type == "b":
                    setattr(self, var_name, value == "True")
                elif expected_type == "i":
                    setattr(self, var_name, int(value))
                elif expected_type == "s":
                    setattr(self, var_name, str(value))
                else:
                    from christine import log
                    log.main.warning("Unknown type code '%s' for user setting '%s'", expected_type, var_name)
                    
            except (ValueError, TypeError) as e:
                from christine import log
                log.main.warning("Error loading user setting '%s' with value '%s': %s", var_name, value, e)

    def set_user_setting(self, name: str, value) -> bool:
        """
        Set a user-configurable setting with validation and immediate database persistence.
        
        Args:
            name: The setting name (must be in user_configurable_vars)
            value: The new value (will be validated and converted)
            
        Returns:
            bool: True if successful, False if validation failed or setting doesn't exist
        """
        if name not in self.user_configurable_vars:
            from christine import log
            log.main.warning("Attempted to set unknown user setting: %s", name)
            return False
            
        setting_config = self.user_configurable_vars[name]
        old_value = getattr(self, name, None)
        
        try:
            # Type validation and conversion
            if setting_config['type'] == 'f':
                validated_value = float(value)
            elif setting_config['type'] == 'i':
                validated_value = int(value)
            elif setting_config['type'] == 'b':
                validated_value = bool(value) if isinstance(value, bool) else str(value).lower() in ('true', '1', 'yes')
            elif setting_config['type'] == 's':
                validated_value = str(value)
            else:
                from christine import log
                log.main.error("Unknown type for setting %s: %s", name, setting_config['type'])
                return False
                
        except (ValueError, TypeError) as e:
            from christine import log
            log.main.warning("Invalid value for setting '%s': %s (%s)", name, value, e)
            return False
        
        # Range validation for numeric types
        if setting_config['type'] in ('f', 'i'):
            if 'min' in setting_config and validated_value < setting_config['min']:
                from christine import log
                log.main.warning("Value %s for setting '%s' below minimum %s", validated_value, name, setting_config['min'])
                return False
            if 'max' in setting_config and validated_value > setting_config['max']:
                from christine import log
                log.main.warning("Value %s for setting '%s' above maximum %s", validated_value, name, setting_config['max'])
                return False
        
        # Update in memory
        setattr(self, name, validated_value)
        
        # Update in database immediately
        success = database.update_status(name, str(validated_value))
        
        # If update failed, try adding the setting
        if not success:
            success = database.add_status(name, str(validated_value), setting_config['type'])
        
        if success:
            from christine import log
            log.main.info("User setting changed: %s = %s (was %s)", name, validated_value, old_value)

            # Push live Wernicke tuning updates to the subprocess immediately.
            if name.startswith("wernicke_"):
                try:
                    wernicke_module = sys.modules.get("christine.wernicke")
                    if wernicke_module is not None and hasattr(wernicke_module, "wernicke"):
                        wernicke_obj = getattr(wernicke_module, "wernicke")
                        if hasattr(wernicke_obj, "push_runtime_settings"):
                            wernicke_obj.push_runtime_settings()
                except Exception as ex:
                    log.main.warning("Failed to push runtime Wernicke setting update for %s: %s", name, ex)
        else:
            from christine import log
            log.main.error("Failed to persist user setting: %s = %s", name, validated_value)
            # Revert the in-memory change if database update failed
            if old_value is not None:
                setattr(self, name, old_value)
        
        return success
    
    def get_user_settings(self) -> dict:
        """
        Get all user-configurable settings with their current values and metadata.
        Perfect for web interface consumption.

        The 'group'/'group_icon' fields let the web UI render its own sections from
        this registry. Before that, index.tpl hardcoded every control by hand and
        34 of 84 settings were silently invisible - anything added here simply
        never appeared. Keep these fields populated for new settings.

        Returns:
            dict: {setting_name: {'value': current_value, 'type': type, 'min': min, 'max': max, 'desc': description, 'help': help_text, 'default': default_value, 'group': group, 'group_icon': icon, 'display': display_hint}}
        """
        settings = {}
        for name, config in self.user_configurable_vars.items():
            settings[name] = {
                'value': getattr(self, name, None),
                'type': config['type'],
                'min': config.get('min'),
                'max': config.get('max'),
                'desc': config.get('desc', name),
                'help': config.get('help', ''),
                'default': config.get('default', 'N/A'),
                'group': config.get('group', 'Advanced Settings'),
                'group_icon': config.get('group_icon', '\U0001F527'),
                'step': config.get('step'),
                'display': config.get('display'),
            }
        return settings
        
    def get_dynamic_memory_folding_delay(self, message_count: int) -> float:
        """Calculate dynamic memory folding delay based on message count.
        More messages = shorter delay. Less messages = longer delay."""
        
        if message_count <= self.memory_folding_min_narratives:
            return self.memory_folding_max_delay
        
        # Calculate scaling factor: more messages = shorter delay
        # At min_narratives (25), use max_delay (20 min)
        # At double min_narratives (50), use base_delay (8 min)  
        # Beyond that, delay continues to decrease
        scaling_factor = max(0.3, self.memory_folding_min_narratives / message_count)
        
        # Calculate delay: starts at max_delay, scales down to base_delay, then lower
        dynamic_delay = self.memory_folding_base_delay + ((self.memory_folding_max_delay - self.memory_folding_base_delay) * scaling_factor)
        
        # Ensure we don't go below 2 minutes for very high message counts
        return max(120, dynamic_delay)

    def attempt_primary_api_restoration(self):
        """Try to restore primary APIs if they become available again."""
        from christine.api_selector import api_selector
        from christine import log
        
        try:
            if api_selector.attempt_primary_restoration():
                log.parietal_lobe.info("Successfully restored one or more primary APIs")
        except Exception as ex:
            log.parietal_lobe.error("Error during primary API restoration attempt: %s", ex)

# Instantiate
STATE = Status()
