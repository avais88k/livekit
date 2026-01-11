import asyncio
import subprocess
import json
import time
from aiohttp import web
from datetime import datetime, timezone
import os
from dotenv import load_dotenv

# Load environment variables from .env.local
load_dotenv('.env.local')

# Global storage for alerts
pending_alerts = {}

# File path for saving incoming data
INCOMING_FILE = "incoming.txt"

def is_outbound_caller_active():
    """Check if OUTBOUND_CALLER_ACTIVE is set to TRUE"""
    active = os.getenv('OUTBOUND_CALLER_ACTIVE', 'FALSE').upper()
    return active == 'TRUE'

async def save_to_file(data, status="received"):
    """Save incoming data to local file"""
    try:
        timestamp = datetime.now(timezone.utc).isoformat()
        
        log_entry = {
            "timestamp": timestamp,
            "status": status,
            "data": data
        }
        
        # Append to file (create if doesn't exist)
        with open(INCOMING_FILE, 'a', encoding='utf-8') as f:
            f.write(json.dumps(log_entry, indent=2))
            f.write("\n" + "="*80 + "\n")  # Separator between entries
        
        print(f"Data saved to {INCOMING_FILE}")
        return True
        
    except Exception as e:
        print(f"Error saving to file: {e}")
        return False

async def outbound_call_from_landing_page(request):
    try:
        data = await request.json()
        
        # Basic fields
        CIO_id = data.get("CIO_id")
        called = data.get("called")
        calendly_uuid = data.get("calendly_meeting_id")
        meeting_date_time = data.get("meeting_time")
        name = data.get("name_surname")
        phone_number = data.get("phone_number")
        email = data.get("email")
        users_timezone = data.get("users_timezone")
        sales_user_name = data.get("SDR_name")
        callabe = data.get("callabe")

        # Keywords (extract top 3 only)
        keywords_list = data.get("keywordsList", [])
        keywords = [kw.get("keyword") for kw in keywords_list if "keyword" in kw][:3]

        # GMB data
        gmbdata = data.get("gmbdata", {})
        business_name = gmbdata.get("name")
        address = gmbdata.get("address")
        industry = gmbdata.get("type")

        # Validation
        if not phone_number:
            return web.json_response({"error": "phone_number required"}, status=400)

        # Clean phone number
        clean_phone = phone_number.replace(" ", "").replace("-", "")

        # Customer info
        customer_info = {
            "calendly_uuid": calendly_uuid,
            "meeting_date_time": __import__("datetime").datetime.fromtimestamp(meeting_date_time/1000).isoformat() if meeting_date_time else None,
            "name": name,
            "email": email,
            "users_timezone": users_timezone,
            "sales_user_name": sales_user_name,
            "keywords": keywords,
            "phone_number": clean_phone,
            "business_name": business_name,
            "address": address,
            "industry": industry,
            "callabe": callabe
        }

        # Save request
        file_data = {
            "phone_number": clean_phone,
            "customer_info": customer_info,
           #"raw_request": data
        }
        await save_to_file(file_data, status="received")

        # Get and log the OUTBOUND_CALLER_ACTIVE value
        outbound_active_value = os.getenv('OUTBOUND_CALLER_ACTIVE', 'FALSE')
        print(f"[LOG] OUTBOUND_CALLER_ACTIVE from .env.local: {outbound_active_value}")
        
        # Check if outbound caller is active
        if not is_outbound_caller_active():
            print(f"[LOG] Outbound caller is DISABLED. Rejecting request.")
            return web.json_response({
                "status": "disabled",
                "message": "Data saved. Outbound caller is currently disabled. Please enable it first."
            }, status=503)

        print(f"[LOG] Outbound caller is ENABLED. Processing request.")

        # Check if callabe is true
        if not callabe:
            print(f"[LOG] Callabe is False or not set. Skipping LiveKit trigger.")
            return web.json_response({
                "status": "success",
                "phone_number": clean_phone,
                "name_surname": name,
                "CIO_id": CIO_id,
                "source": "landing_page",
                "saved_to_file": True,
                "livekit_triggered": False,
                "message": "Data saved. Call not triggered as callabe is not true."
            })

        print(f"[LOG] Callabe is True. Triggering LiveKit dispatch call.")

        # **ADD THIS: Trigger LiveKit dispatch call**
        metadata = {"phone_number": clean_phone, "customer_info": customer_info}
        
        cmd = f"set -a && source .env.local && set +a && lk dispatch create --new-room --agent-name outbound-caller --metadata '{json.dumps(metadata)}'"
        
        result = subprocess.run(cmd, shell=True, capture_output=True, text=True, 
                              cwd="/root/livekit/livekit.xxxxxxxxxxxxxxxxx/outbound-python",
                              executable="/bin/bash")
        
        livekit_success = result.returncode == 0
        return web.json_response({
            "status": "success" if livekit_success else "partial_success",
            "phone_number": clean_phone,
            "name_surname": name,
            "CIO_id": CIO_id,
            "source": "landing_page",
            "saved_to_file": True,
            "livekit_triggered": livekit_success,
            "livekit_error": result.stderr if not livekit_success else None
        })

    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)

async def handle_priority_alert(request):
    try:
        data = await request.json()
        call_id = data.get("call_id")
        
        if not call_id:
            return web.json_response({"error": "Missing call_id"}, status=400)
        
        # Store alert for the specific call
        pending_alerts[call_id] = {
            "has_alert": True,
            "alert": data,
            "timestamp": time.time()
        }
        
        return web.json_response({"status": "received", "call_id": call_id})
        
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)

async def get_alert(request):
    call_id = request.match_info['call_id']
    
    if call_id in pending_alerts:
        alert = pending_alerts.pop(call_id)  # Remove after retrieving
        return web.json_response(alert)
    else:
        return web.json_response({"has_alert": False})

if __name__ == '__main__':
    app = web.Application()
    app.router.add_post('/outbound_call_from_local_landing_page', outbound_call_from_landing_page)
    app.router.add_post('/priority_alert', handle_priority_alert)
    app.router.add_get('/get_alert/{call_id}', get_alert)

    web.run_app(app, host='0.0.0.0', port=9071)