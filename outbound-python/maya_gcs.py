from __future__ import annotations

import asyncio
import logging
from dotenv import load_dotenv
import json
import os
from typing import Any
from google.cloud import storage
import aiohttp
import uuid
import time
from datetime import datetime
import base64
import io
from aiohttp import web
import subprocess
from livekit import rtc, api
from livekit.agents import (
    AgentSession,
    Agent,
    JobContext,
    function_tool,
    RunContext,
    get_job_context,
    cli,
    WorkerOptions,
    RoomInputOptions,
)
from livekit.plugins import (
    deepgram,
    openai,
    elevenlabs,
    silero,
    noise_cancellation,  # noqa: F401
)
from livekit.plugins.turn_detector.english import EnglishModel


# load environment variables, this is optional, only used for local development
load_dotenv(dotenv_path=".env.local")
logger = logging.getLogger("outbound-caller")
logger.setLevel(logging.INFO)

# Use the working trunk ID from the test
outbound_trunk_id = "xxxxxxxxxxxxxxx"
# os.getenv("SIP_OUTBOUND_TRUNK_ID")

def load_prompt():
    """Load prompt from prompt.md file"""
    try:
        with open("prompt.md", "r", encoding="utf-8") as f:
            return f.read()
    except FileNotFoundError:
        logger.error("prompt.md file not found in the current directory")
        return "Default prompt: You are Maya, an outbound onboarding assistant for  Local service."

class OutboundCaller(Agent):
    def __init__(
        self,
        *,
        customer_info: dict[str, Any],
        dial_info: dict[str, Any],
    ):
        # Load prompt from prompt.md file
        prompt_content = load_prompt()
        
        # Insert customer info into the prompt
        customer_info_json = json.dumps(customer_info, indent=2)
        instructions = prompt_content.replace('{{ customerInfo }}', customer_info_json)
        
        super().__init__(instructions=instructions)
        
        # keep reference to the participant for transfers
        self.participant: rtc.RemoteParticipant | None = None
        self.dial_info = dial_info
        self.customer_info = customer_info
        
        # Initialize call tracking data
        self.call_start_time = None
        self.call_transcript = []
        self.call_unique_id = str(uuid.uuid4())
        
        # Call duration enforcement
        self.max_call_duration = 30 * 60  # 20 minutes in seconds
        self.duration_check_task = None
        
        # Customer silence timeout
        self.customer_silence_timeout = 120  # 120 seconds
        self.last_customer_speech_time = None
        self.silence_check_task = None
        
        # Loop detection
        self.loop_detection_task = None
        self.recent_agent_messages = []
        self.recent_customer_messages = []
        self.max_loop_count = 5  # If same message repeated 5 times, it's a loop
        
        # Recording data
        self.egress_id = None
        self.recording_active = False
        
        # Alert handling
        self.alert_queue = asyncio.Queue()
        self.pending_announcements = []
        self.current_session = None
        # Conversation state tracking - stores all variables collected during conversation
        self.conversation_variables = {
            "name": customer_info.get("name"),
            "email": customer_info.get("email"),
            "old_phone_number": customer_info.get("phone_number"),
            "phone_number": None,
            "business_name": customer_info.get("business_name"),
            "address": customer_info.get("address"),
            "industry": customer_info.get("industry"),
            "keywords": customer_info.get("keywords"),
            "meeting_date_time": customer_info.get("meeting_date_time"),
            "corrected_meeting_date_time": None,
            "calendly_uuid": customer_info.get("calendly_uuid"),
            "sales_user_name": customer_info.get("sales_user_name"),
            "users_timezone": customer_info.get("users_timezone"),
            "discovery": None,
            "marketing_efforts": None,
            "marketing_details": None
        }
        
        logger.info(f"Call {self.call_unique_id} initialized")

    def set_participant(self, participant: rtc.RemoteParticipant):
        self.participant = participant
        # Start tracking call time when participant joins
        self.call_start_time = time.time()

    # Method to add transcript entries
    def add_to_transcript(self, speaker: str, text: str):
        """Add an entry to the call transcript"""
        timestamp = datetime.now().isoformat()
        self.call_transcript.append({
            "timestamp": timestamp,
            "speaker": speaker,
            "text": text
        })
        #logger.info(f"Added to transcript - {speaker}: {text}")
        
        # Update last customer speech time for silence detection
        if speaker == "Customer":
            self.last_customer_speech_time = time.time()
        
        # Track recent messages for loop detection
        if speaker == "Agent":
            self.recent_agent_messages.append(text)
            if len(self.recent_agent_messages) > 10:
                self.recent_agent_messages.pop(0)
        elif speaker == "Customer":
            self.recent_customer_messages.append(text)
            if len(self.recent_customer_messages) > 10:
                self.recent_customer_messages.pop(0)

    async def poll_for_alerts(self):
        """Poll the separate webhook server for priority alerts"""
        while True:
            try:
                async with aiohttp.ClientSession() as session:
                    async with session.get(f"http://localhost:9071/get_alert/{self.call_unique_id}") as response:
                        if response.status == 200:
                            alert_data = await response.json()
                            if alert_data.get("has_alert"):
                                await self.handle_priority_alert(alert_data["alert"])
                
                await asyncio.sleep(2)  # Poll every 2 seconds
                
            except Exception as e:
                logger.error(f"Error polling for alerts: {e}")
                await asyncio.sleep(5)

    async def monitor_customer_silence(self):
        """Monitor customer silence and end call if no speech for 60 seconds"""
        try:
            while True:
                await asyncio.sleep(5)  # Check every 5 seconds
                
                if self.last_customer_speech_time:
                    silence_duration = time.time() - self.last_customer_speech_time
                    
                    if silence_duration >= self.customer_silence_timeout:
                        logger.info(f"Call {self.call_unique_id}: Customer silent for {silence_duration:.1f} seconds, ending call")
                        
                        # Add to transcript
                        self.add_to_transcript("System", f"Call ended due to customer silence ({silence_duration:.1f}s)")
                        
                        # End the call
                        await self.handle_call_end("customer_silence_timeout")
                        await self.hangup()
                        break
                        
        except asyncio.CancelledError:
            logger.info(f"Customer silence monitoring cancelled for {self.call_unique_id}")
        except Exception as e:
            logger.error(f"Error in monitor_customer_silence: {e}")

    async def monitor_call_duration(self):
        """Monitor call duration and end call if it exceeds max duration"""
        try:
            # Wait for max duration
            await asyncio.sleep(self.max_call_duration)
            
            if self.call_start_time:
                logger.info(f"Call {self.call_unique_id}: Maximum duration (20 minutes) reached, ending call")
                
                # End the call immediately
                await self.handle_call_end("max_duration_reached")
                await self.hangup()
                
        except asyncio.CancelledError:
            logger.info(f"Call duration monitoring cancelled for {self.call_unique_id}")
        except Exception as e:
            logger.error(f"Error in monitor_call_duration: {e}")

    async def detect_conversation_loop(self):
        """Detect if conversation is stuck in a repetitive loop"""
        try:
            await asyncio.sleep(30)  # Wait 30 seconds before starting checks
            
            while True:
                await asyncio.sleep(10)  # Check every 10 seconds
                
                # Check if agent is stuck saying the same thing
                if len(self.recent_agent_messages) >= self.max_loop_count:
                    last_messages = self.recent_agent_messages[-self.max_loop_count:]
                    
                    # Check if all messages are very similar (e.g., all contain "Hello")
                    hello_count = sum(1 for msg in last_messages if "Hello" in msg or "hello" in msg)
                    
                    if hello_count >= self.max_loop_count:
                        logger.warning(f"Call {self.call_unique_id}: Detected conversation loop - terminating")
                        
                        # Add to transcript
                        self.add_to_transcript("System", "Call terminated due to conversation loop detection")
                        
                        # End the call
                        await self.handle_call_end("conversation_loop_detected")
                        await self.hangup()
                        break
                
                # Check if customer is stuck saying the same thing
                if len(self.recent_customer_messages) >= self.max_loop_count:
                    last_messages = self.recent_customer_messages[-self.max_loop_count:]
                    hello_count = sum(1 for msg in last_messages if "Hello" in msg or "hello" in msg)
                    
                    if hello_count >= self.max_loop_count:
                        logger.warning(f"Call {self.call_unique_id}: Customer stuck in loop - terminating")
                        self.add_to_transcript("System", "Call terminated due to customer loop detection")
                        await self.handle_call_end("customer_loop_detected")
                        await self.hangup()
                        break
                        
        except asyncio.CancelledError:
            logger.info(f"Loop detection cancelled for {self.call_unique_id}")
        except Exception as e:
            logger.error(f"Error in detect_conversation_loop: {e}")

    async def start_webhook_server(self):
        """Start processing alerts from polling"""
        try:
            logger.info(f"🔗 Call {self.call_unique_id} ready to receive alerts")
            
            # Start processing alerts from the queue
            asyncio.create_task(self.process_alert_queue())
            asyncio.create_task(self.poll_for_alerts())
            
        except Exception as e:
            logger.error(f"Failed to start alert processing for call {self.call_unique_id}: {e}")
    
    async def process_alert_queue(self):
        """Process alerts from the queue"""
        while True:
            try:
                # Wait for an alert in the queue
                alert = await self.alert_queue.get()
                await self.handle_priority_alert(alert)
                self.alert_queue.task_done()
                
            except Exception as e:
                logger.error(f"Error processing alert queue for call {self.call_unique_id}: {e}")
                await asyncio.sleep(1)
    
    async def handle_priority_alert(self, alert: dict):
        """Handle incoming priority alert and make agent speak it"""
        message = alert.get("message", "Priority alert received")
        priority = alert.get("priority", "high")
        
        logger.info(f"🚨 PRIORITY ALERT ({priority}) for call {self.call_unique_id}: {message}")
        
        # Add to transcript for record keeping
        self.add_to_transcript("System Alert", f"PRIORITY: {message}")
        
        # Create announcement based on priority level
        if priority == "urgent":
            announcement = f"Excuse me, I just received an urgent message: {message}"
        elif priority == "high":
            announcement = f"I just received an important message: {message}"
        else:
            announcement = f"I just received a message: {message}"
        
        # Queue the announcement for the agent to pick up via check_for_alerts
        announcement_data = {
            "id": alert.get("id", str(uuid.uuid4())),
            "message": announcement,
            "priority": priority,
            "timestamp": alert.get("timestamp", datetime.now().isoformat())
        }
        
        # Add to pending announcements list
        self.pending_announcements.append(announcement_data)
        
        logger.info(f"🗣️ Announcement queued for agent in call {self.call_unique_id}: {announcement}")
        logger.info(f"Total pending announcements: {len(self.pending_announcements)}")
        
        # Also add to transcript as if agent said it (for immediate logging)
        self.add_to_transcript("Agent", announcement)

    def set_session(self, session):
        """Store session reference for alert announcements"""
        self.current_session = session
        logger.info(f"Session reference stored for alert announcements in call {self.call_unique_id}")

    async def start_recording(self, room_name: str):
        """Start recording using LiveKit Egress"""
        try:
            job_ctx = get_job_context()
            
            # Debug: Check if environment variables are loaded
            logger.info(f"🎬 Attempting to start recording for room: {room_name}")
            logger.info(f"📦 GCS_BUCKET_NAME: {os.getenv('GCS_BUCKET_NAME')}")
            logger.info(f"🔑 GCS_CREDENTIALS_JSON exists: {bool(os.getenv('GCS_CREDENTIALS_JSON'))}")
            
            # Start room composite recording to GCS
            response = await job_ctx.api.egress.start_room_composite_egress(
                api.RoomCompositeEgressRequest(
                    room_name=room_name,
                    layout="speaker",
                    audio_only=True,
                    file_outputs=[
                        api.EncodedFileOutput(
                            file_type=api.EncodedFileType.MP4,
                            filepath=f"call-recordings/{self.call_unique_id}.mp4",
                            gcp=api.GCPUpload(
                                bucket=os.getenv("GCS_BUCKET_NAME"),
				credentials=os.getenv("GCS_CREDENTIALS_JSON")
                            ),
                        )
                    ],
                )
            )
            
            self.egress_id = response.egress_id
            self.recording_active = True
            logger.info(f"✅ Recording started SUCCESSFULLY with egress ID: {self.egress_id}")
            
        except Exception as e:
            logger.error(f"❌ Failed to start recording: {e}")
            logger.error(f"Error type: {type(e).__name__}")
            logger.error(f"Full error: {repr(e)}")
            self.recording_active = False
            self.egress_id = None
                        
    async def stop_recording(self):
        """Stop the egress recording"""
        if self.egress_id:
            try:
                job_ctx = get_job_context()
                await job_ctx.api.egress.stop_egress(
                    api.StopEgressRequest(egress_id=self.egress_id)
                )
                logger.info(f"Recording stopped: {self.egress_id}")
                return f"gs://{os.getenv('GCS_BUCKET_NAME')}/call-recordings/{self.call_unique_id}.mp4"
            except Exception as e:
                logger.error(f"Failed to stop recording: {e}")
        return None

    async def hangup(self):
        """Helper function to hang up the call by deleting the room"""
        job_ctx = get_job_context()
        await job_ctx.api.room.delete_room(
            api.DeleteRoomRequest(
                room=job_ctx.room.name,
            )
        )

    @function_tool()
    async def check_for_alerts(self, ctx: RunContext):
        """Function tool to check and announce any pending alerts"""
        try:
            # Check if there are any pending announcements in the list
            if self.pending_announcements:
                # Get the first announcement from the list
                announcement = self.pending_announcements.pop(0)
                message = announcement.get("message", "No message available")
                logger.info(f"📢 Agent announcing: {message}")
                self.add_to_transcript("Agent", message)
                return message
            else:
                # No pending announcements
                return "No pending announcements"
        except Exception as e:
            logger.error(f"Error in check_for_alerts: {e}")
            return "Error checking for alerts"



    async def generate_call_summary(self):
        """Generate a summary of the call using the transcript"""
        if not self.call_transcript:
            return "No conversation recorded"
        
        # Create transcript text
        transcript_text = "\n".join([
            f"{entry['speaker']}: {entry['text']}" 
            for entry in self.call_transcript
        ])
        
        # Simple summary based on transcript length and content
        summary = f"Call completed with {len(self.call_transcript)} exchanges. "
        
        if len(transcript_text) > 100:
            summary += "Detailed conversation took place covering customer onboarding and service details."
        else:
            summary += "Brief conversation completed."
            
        return summary

    @function_tool()
    async def post_data(self, ctx: RunContext, message: str):
        """
        Universal data posting function for various operations including:
        - Query: post_data(message:"query is 'query', function is 'query'")
        - Add_customer_information: post_data with all customer details
        - send_text: post_data(message:"name is 'name', number is 'phone_number', email is 'email', task is send_text")
        
        Args:
            message: The formatted message containing the operation details
        """
        # Generate unique tool call ID
        tool_call_id = str(uuid.uuid4())
        
        logger.info(f"post_data called with message: {message}, tool_call_id: {tool_call_id}")
        
        # Debug: Also capture this interaction in transcript
        self.add_to_transcript("System", f"Function called: {message}")
        
        # Filler messages during processing
        filler_messages = [
            "Please wait a moment while I check the system...",
            "Kindly hold on while I verify the system...",
            "Please bear with me while I check the system...",
            "One moment please, I am checking the system now..."
        ]
        
        # Set up customer interruption handler
        import random
        filler_spoken = False
        
        async def handle_customer_speech():
            nonlocal filler_spoken
            if not filler_spoken:
                filler = random.choice(filler_messages)
                await ctx.session.say(filler)
                self.add_to_transcript("Agent", filler)
                filler_spoken = True
        
        # Listen for customer speech during processing
        original_add_to_transcript = self.add_to_transcript
        def monitored_add_to_transcript(speaker, text):
            if speaker == "Customer" and not filler_spoken:
                asyncio.create_task(handle_customer_speech())
            return original_add_to_transcript(speaker, text)
        
        self.add_to_transcript = monitored_add_to_transcript
        
        webhook_url = "https://ai.media.co/webhook/from_lk"
        
        # Prepare payload for webhook
        payload = {
            "tool_call_id": tool_call_id,  # Unique identifier for this specific call
            "message": message,
            "participant_identity": self.participant.identity if self.participant else None,
            "customer_info": self.customer_info,
            "call_id": self.call_unique_id,
            "webhook_port": 9071,
            "timestamp": asyncio.get_event_loop().time()
        }
        
        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(
                    webhook_url,
                    json=payload,
                    headers={"Content-Type": "application/json"},
                    timeout=aiohttp.ClientTimeout(total=30)
                ) as response:
                    if response.status == 200:
                        response_data = await response.json()
                        
                        # Verify the response matches our tool call
                        response_tool_call_id = response_data.get("tool_call_id")
                        if response_tool_call_id != tool_call_id:
                            logger.warning(f"Tool call ID mismatch! Expected: {tool_call_id}, Got: {response_tool_call_id}")
                            return "Error: Response mismatch, please try again"
                        
                        logger.info(f"Webhook response for {tool_call_id}: {response_data}")
                        
                        # Also capture the response in transcript
                        self.add_to_transcript("System", f"Response received: {response_data.get('message', 'No message')}")
                        
                        # Restore original add_to_transcript
                        self.add_to_transcript = original_add_to_transcript
                        
                        return response_data.get("message", "Operation completed successfully")
                    else:
                        logger.error(f"Webhook error: HTTP {response.status}")
                        return f"Error: HTTP {response.status}"
                        
        except aiohttp.ClientError as e:
            logger.error(f"Network error calling webhook: {e}")
            # Restore original add_to_transcript
            self.add_to_transcript = original_add_to_transcript
            return "Network error occurred"
        except asyncio.TimeoutError:
            logger.error("Webhook request timed out")
            # Restore original add_to_transcript
            self.add_to_transcript = original_add_to_transcript
            return "Request timed out"
        except Exception as e:
            logger.error(f"Unexpected error calling webhook: {e}")
            # Restore original add_to_transcript
            self.add_to_transcript = original_add_to_transcript
            return "Unexpected error occurred"

    async def handle_call_end(self, reason="unknown"):
        """Handle call ending regardless of how it ends - sends data to webhook"""
        logger.info(f"Handling call end for {self.participant.identity if self.participant else 'unknown'}, reason: {reason}")
        
        # Stop recording and get GCS path
        recording_path = await self.stop_recording()
        
        # Calculate call duration
        call_duration = 0
        if self.call_start_time:
            call_duration = time.time() - self.call_start_time

        # Generate call summary
        call_summary = await self.generate_call_summary()

        # Get job context
        try:
            job_ctx = get_job_context()
        except Exception as e:
            logger.warning(f"Could not get job context: {e}")
            return

        # Prepare comprehensive call data
        call_data = {
            "tool_call_id": str(uuid.uuid4()),
            "call_unique_id": self.call_unique_id,
            "originating_number": self.dial_info.get("phone_number"),
            "destination_number": self.customer_info.get("phone_number"),
            "call_duration_seconds": round(call_duration, 2),
            "call_start_time": datetime.fromtimestamp(self.call_start_time).isoformat() if self.call_start_time else None,
            "call_end_time": datetime.now().isoformat(),
            "transcript": self.call_transcript,
            "call_summary": call_summary,
            "customer_info": self.customer_info,
            "conversation_variables": self.conversation_variables,  # All collected variables as JSON
            "participant_identity": self.participant.identity if self.participant else None,
            "room_name": job_ctx.room.name if hasattr(job_ctx, 'room') else "unknown",
            "call_end_reason": reason,
            "recording_gcs_path": recording_path  # GCS path
        }

        # Send to webhook
        webhook_url = "https://ai.media.co/webhook/call_ended_lk"
        
        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(
                    webhook_url,
                    json=call_data,
                    headers={"Content-Type": "application/json"},
                    timeout=aiohttp.ClientTimeout(total=30)
                ) as response:
                    if response.status == 200:
                        response_data = await response.json()
                        logger.info(f"Call end data sent successfully (reason: {reason}): {response_data}")
                    else:
                        logger.error(f"Failed to send call end data: HTTP {response.status}")
                        
        except Exception as e:
            logger.error(f"Error sending call end data to webhook: {e}")

    @function_tool()
    async def endcall(self, ctx: RunContext):
        """Called when the conversation should end - sends comprehensive call data to webhook"""
        logger.info(f"ending the call for {self.participant.identity}")

        # let the agent finish speaking
        current_speech = ctx.session.current_speech
        if current_speech:
            try:
                await ctx.wait_for_playout()
            except Exception as e:
                logger.warning(f"Could not wait for playout: {e}")

        # Handle call end via the unified handler
        await self.handle_call_end("agent_initiated")

        # Finally, hang up the call
        await self.hangup()


async def entrypoint(ctx: JobContext):
    logger.info(f"connecting to room {ctx.room.name}")
    await ctx.connect()

    # when dispatching the agent, we'll pass it the appropriate info to dial the user
    # dial_info is a dict with the following keys:
    # - phone_number: the phone number to dial
    # - transfer_to: the phone number to transfer the call to when requested
    dial_info = json.loads(ctx.job.metadata)
    participant_identity = phone_number = dial_info["phone_number"]

    # Customer information - this would typically come from your database
    # Based on the prompt.md structure
    customer_info = dial_info.get("customer_info", {
    "name": "Unknown Customer",
    "email": "unknown@example.com",
    "phone_number": "phone_number",
    "business_name": "Unknown Business",
    "address": "Unknown Address",
    "industry": "Unknown Industry",
    "keywords": "Unknown Keywords",
    "meeting_date_time": "meeting_date_time",
    "calendly_uuid": "calendly_uuid",
    "sales_user_name": "Unknown Sales Rep"
    })

    # Create LLM instance early for datetime correction
    llm = openai.LLM(model="gpt-4o", temperature=0.3)
    
    # Generate corrected meeting datetime BEFORE creating agent
    try:
        meeting_datetime = customer_info.get("meeting_date_time")
        user_timezone = customer_info.get("users_timezone")
        
        if meeting_datetime and user_timezone:
            prompt = f"""Convert this meeting date and time to the user's timezone and format it in a natural, conversational way without mentioning the timezone.

Meeting date/time: {meeting_datetime}
User timezone: {user_timezone}

Return only the converted date and time in a natural format like "Monday, December Twenty Third at Two Thirty PM" without any timezone information."""
            
            from livekit.agents.llm import ChatContext
            chat_ctx = ChatContext()
            chat_ctx.add_message(role="user", content=prompt)
            stream = llm.chat(chat_ctx=chat_ctx)
            content = ""
            async for chunk in stream:
                if hasattr(chunk, 'delta') and chunk.delta and chunk.delta.content:
                    content += chunk.delta.content
            corrected_datetime = content.strip()
            
            customer_info["corrected_meeting_date_time"] = corrected_datetime
            logger.info(f"Generated corrected meeting datetime: {corrected_datetime}")
        else:
            logger.warning("Missing meeting_date_time or users_timezone")
            
    except Exception as e:
        logger.warning(f"Failed to generate corrected meeting datetime: {e}")

    agent = OutboundCaller(
        customer_info=customer_info,
        dial_info=dial_info,
    )

    # Create TTS instance (maya: 4Hvi72ZxCDhpLzRF2eL)
    tts = elevenlabs.TTS(
        voice_id="NHjG3gYsiwhncLX4Nfhc",
        model="eleven_turbo_v2_5",
        voice_settings=elevenlabs.VoiceSettings(
            stability=0.5,
            similarity_boost=0.75,
            style=0.0,
            use_speaker_boost=True,
        ),
    )

    # --------------------------
    # START: Pre-warm LLM and TTS
    try:
        llm.prewarm()
        tts.prewarm()
        logger.info("✅ LLM and TTS pre-warm completed")
    except Exception as e:
        logger.warning(f"Warm-up failed: {e}")
    # END: Pre-warm
    # --------------------------

    # IMPROVED SESSION CONFIG: Better audio handling to prevent feedback loops
    session = AgentSession(
        vad=silero.VAD.load(
            min_silence_duration=0.3  # Increase from default 0.5s to reduce false detections
        ),
        stt=deepgram.STT(),
        tts=tts,  # Use prewarmed TTS
        llm=llm,  # Use prewarmed LLM
        
        # Add false interruption handling to prevent audio feedback loops
        false_interruption_timeout=0.5,  # Wait before declaring false interruption
        resume_false_interruption=True,   # Resume speaking if it was a false interruption
        min_interruption_duration=0.5,    # default 0.5s
    )

    # start the session first before dialing, to ensure that when the user picks up
    # the agent does not miss anything the user says
    session_started = asyncio.create_task(
        session.start(
            agent=agent,
            room=ctx.room,
            # REMOVED noise_cancellation - it was failing and may have been causing issues
            # room_input_options=RoomInputOptions(
            #     noise_cancellation=noise_cancellation.BVCTelephony(),
            # ),
        )
    )

        # `create_sip_participant` starts dialing the user
    try:
        await ctx.api.sip.create_sip_participant(
            api.CreateSIPParticipantRequest(
                room_name=ctx.room.name,
                sip_trunk_id=outbound_trunk_id,
                sip_call_to=phone_number,
                participant_identity=participant_identity,
                # function blocks until user answers the call, or if the call fails
                wait_until_answered=True,
            )
        )

        # wait for the agent session start and participant join
        await session_started
        participant = await ctx.wait_for_participant(identity=participant_identity)
        logger.info(f"participant joined: {participant.identity}")

        agent.set_participant(participant)
        
        # Set session reference for alert announcements
        agent.set_session(session)
        
        # Initialize customer speech tracking after participant joins
        agent.last_customer_speech_time = time.time()
        
        # Add delay before initial message
        await asyncio.sleep(1)
        
        # Speak initial message
        initial_message = f"Hello this is Maya from  media, is anyone there?"
        await session.say(initial_message)
        agent.add_to_transcript("Agent", initial_message)
        logger.info(f"Initial message spoken: {initial_message}")
        
        # Start call duration monitoring (20-minute hard cutoff)
        agent.duration_check_task = asyncio.create_task(agent.monitor_call_duration())
        logger.info(f"Call duration monitoring started - will auto-end at {agent.max_call_duration/60} minutes")
        
        # Start customer silence monitoring (60-second timeout)
        agent.silence_check_task = asyncio.create_task(agent.monitor_customer_silence())
        logger.info(f"Customer silence monitoring started - will auto-end after {agent.customer_silence_timeout} seconds of silence")
        
        # Start loop detection (detect stuck conversations)
        agent.loop_detection_task = asyncio.create_task(agent.detect_conversation_loop())
        logger.info(f"Loop detection started - will auto-end if conversation gets stuck")
        
        # START WEBHOOK SERVER FOR PRIORITY ALERTS
        await agent.start_webhook_server()
        
        # Set up disconnect handlers FIRST (before recording setup that might crash)
        call_ended = False
        
        @ctx.room.on("participant_disconnected") 
        def on_participant_disconnected(participant_disconnected: rtc.RemoteParticipant):
            nonlocal call_ended
            if not call_ended and participant_disconnected.identity == participant_identity:
                call_ended = True
                # Cancel monitoring tasks
                if agent.duration_check_task and not agent.duration_check_task.done():
                    agent.duration_check_task.cancel()
                if agent.silence_check_task and not agent.silence_check_task.done():
                    agent.silence_check_task.cancel()
                if agent.loop_detection_task and not agent.loop_detection_task.done():
                    agent.loop_detection_task.cancel()
                logger.info(f"Participant {participant_disconnected.identity} disconnected - sending call end data")
                asyncio.create_task(agent.handle_call_end("participant_disconnect"))
        
        try:
            @session.on("disconnected")
            def on_session_disconnected():
                nonlocal call_ended
                if not call_ended:
                    call_ended = True
                    logger.info("Session disconnected - sending call end data")
                    asyncio.create_task(agent.handle_call_end("session_disconnect"))
        except Exception as e:
            logger.warning(f"Could not set up session disconnect handler: {e}")
        
        # Start recording (this might fail but webhook handlers are already set up)
        try:
            await agent.start_recording(ctx.room.name)
        except Exception as e:
            logger.error(f"Recording setup failed: {e}")
            # Continue without recording

        # Transcript capture using exact approach from JavaScript example
        try:
            # Event listener for user's speech (UserInputTranscribed equivalent)
            @session.on("user_input_transcribed")
            def on_user_input_transcribed(event):
                user_message = getattr(event, 'transcript', None)
                if user_message:
                    logger.info(f"User: {user_message}")
                    agent.add_to_transcript("Customer", user_message)
            
            logger.info("UserInputTranscribed event listener added")
            
        except Exception as e:
            logger.warning(f"Could not set up UserInputTranscribed listener: {e}")
        
        try:
            # Event listener for agent's speech (ConversationItemAdded equivalent)
            @session.on("conversation_item_added")
            def on_conversation_item_added(event):
                item = getattr(event, 'item', None)
                if item:
                    agent_message = getattr(item, 'content', None)
                    if agent_message:
                        # Clean up array formatting if it's a list
                        clean_message = agent_message[0] if isinstance(agent_message, list) and len(agent_message) > 0 else str(agent_message)
                        logger.info(f"Agent: {clean_message}")
                        agent.add_to_transcript("Agent", clean_message)
                        
                        # End call when Maya says goodbye
                        if "goodbye" in clean_message.lower():
                            logger.info("Maya said goodbye - ending call")
                            asyncio.create_task(agent.handle_call_end("agent_goodbye"))
                            asyncio.get_event_loop().call_later(1, lambda: asyncio.create_task(agent.hangup()))
            
            logger.info("ConversationItemAdded event listener added")
            
        except Exception as e:
            logger.warning(f"Could not set up ConversationItemAdded listener: {e}")
        
        logger.info("Disconnect handlers set up for call end webhook")
        logger.info("Transcript capture setup complete using specified approach")
        logger.info(f"🚀 Call ID: {agent.call_unique_id}")

    except api.TwirpError as e:
        logger.error(
            f"error creating SIP participant: {e.message}, "
            f"SIP status: {e.metadata.get('sip_status_code')} "
            f"{e.metadata.get('sip_status')}"
        )
        ctx.shutdown()

if __name__ == "__main__":
    # Start LiveKit app
    cli.run_app(
        WorkerOptions(
            entrypoint_fnc=entrypoint,
            agent_name="outbound-caller",
        )
    )