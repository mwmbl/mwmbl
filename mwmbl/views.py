import objgraph
import psutil
from django.shortcuts import render


def memory_view(request):
    process = psutil.Process()
    memory_info = process.memory_info()
    most_common_objects = objgraph.most_common_types(limit=100)
    growth = objgraph.growth(limit=100)
    return render(
        request,
        "mwmbl/memory.html",
        {
            "most_common_objects": most_common_objects,
            "growth": growth,
            "memory_info": memory_info,
        },
    )
